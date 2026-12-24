// Today's checked deals (GET /api/deals), with the same honesty rule as the site's /deals page: only discounts we
// measured ourselves get the "-N%" badge and a crossed-out price; a store's own claim says it's the store's word.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/alerts_bell.dart';
import '../widgets/common.dart';
import '../widgets/price.dart';
import '../widgets/sponsored.dart';
import 'coupons.dart';

class DealsScreen extends StatefulWidget {
  const DealsScreen({super.key});

  @override
  State<DealsScreen> createState() => _DealsScreenState();
}

class _DealsScreenState extends State<DealsScreen> {
  List<Map<String, dynamic>>? _deals;
  num? _checkedAt;
  String? _error;
  String _kind = 'ok'; // ok = measured by us (the real 💯 ones first), store = the store's claim, all
  String? _cat;
  String? _store;
  String _sort = ''; // '' best first (the site's order), pct, low, high
  String _q = '';

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final d = await Api.instance.deals();
      final list = (d['deals'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
      final ok = list.where((x) => x['proven'] == true).length;
      final real = list.where((x) => x['sure'] != null).length;
      setState(() {
        _deals = list;
        _checkedAt = asNum(d['checked_at']);
        // opens on the confirmed tab like the site's /deals: enough measured drops, or a few real (💯) ones
        _kind = (ok >= 12 || real >= 4) && ok < list.length ? 'ok' : 'all';
      });
    } on ApiError catch (e) {
      setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final all = _deals;
    // the site's /deals and /coupons side by side, like its header tabs
    return DefaultTabController(
      length: 2,
      child: Scaffold(
        appBar: AppBar(
          title: const Text('عروض النهارده', style: TextStyle(fontWeight: FontWeight.w800)),
          actions: const [ThemeButton(), AlertsBell()],
          bottom: const TabBar(tabs: [Tab(text: 'العروض'), Tab(text: 'أكواد الخصم')]),
        ),
        body: TabBarView(children: [
          all == null ? LoadState(error: _error, onRetry: _load) : RefreshIndicator(onRefresh: _load, child: _list(all)),
          const CouponsScreen(embedded: true),
        ]),
      ),
    );
  }

  Widget _list(List<Map<String, dynamic>> all) {
    final ok = all.where((d) => d['proven'] == true).length;
    final cats = <String, String>{
      for (final d in all) (d['category'] ?? '').toString(): (d['category_name'] ?? d['category'] ?? '').toString()
    };
    final q = _q.trim().toLowerCase();
    final shown = all.where((d) {
      if (_kind == 'ok' && d['proven'] != true) return false;
      if (_kind == 'store' && d['proven'] == true) return false;
      if (_cat != null && d['category'] != _cat) return false;
      if (_store != null && _storeOf(d) != _store) return false;
      if (q.isNotEmpty && !'${d['title']} ${d['store']} ${d['category_name']}'.toLowerCase().contains(q)) return false;
      return true;
    }).toList();
    num n(Map<String, dynamic> d, String k) => asNum(d[k]) ?? 0;
    if (_sort == 'pct') shown.sort((a, b) => n(b, 'pct').compareTo(n(a, 'pct')));
    if (_sort == 'low') shown.sort((a, b) => n(a, 'price').compareTo(n(b, 'price')));
    if (_sort == 'high') shown.sort((a, b) => n(b, 'price').compareTo(n(a, 'price')));
    final stores = all.map(_storeOf).toSet().toList()..sort();
    return CustomScrollView(slivers: [
      const SliverToBoxAdapter(child: SponsoredBox('deals')),
      SliverToBoxAdapter(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 4, 12, 0),
          child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
            if (_checkedAt != null)
              Text('كل الأسعار متأكد منها من صفحة المنتج، آخر مراجعة ${ago(_checkedAt)}',
                  style: TextStyle(fontSize: 12.5, color: Theme.of(context).colorScheme.onSurfaceVariant)),
            const SizedBox(height: 8),
            TextField(
              onChanged: (v) => setState(() => _q = v),
              decoration: InputDecoration(
                prefixIcon: const Icon(Icons.search),
                hintText: 'دوّر في العروض: سامسونج، غسالة، برفان…',
                filled: true,
                isDense: true,
                border: OutlineInputBorder(borderRadius: BorderRadius.circular(24), borderSide: BorderSide.none),
              ),
            ),
            const SizedBox(height: 8),
            if (ok > 0 && ok < all.length)
              SegmentedButton<String>(
                segments: [
                  ButtonSegment(value: 'ok', label: Text('خصم مؤكد (${arNum(ok)})')),
                  ButtonSegment(value: 'store', label: Text('المتاجر (${arNum(all.length - ok)})')),
                  const ButtonSegment(value: 'all', label: Text('الكل')),
                ],
                selected: {_kind},
                showSelectedIcon: false,
                onSelectionChanged: (s) => setState(() => _kind = s.first),
              ),
            const SizedBox(height: 8),
            Row(children: [
              Expanded(
                child: _Pick(
                  value: _sort,
                  items: const {'': 'الأحسن الأول', 'pct': 'أكبر خصم', 'low': 'الأرخص الأول', 'high': 'الأغلى الأول'},
                  onChanged: (v) => setState(() => _sort = v ?? ''),
                ),
              ),
              if (stores.length > 1) ...[
                const SizedBox(width: 8),
                Expanded(
                  child: _Pick(
                    value: _store ?? '',
                    items: {'': 'كل المتاجر', for (final st in stores) st: st},
                    onChanged: (v) => setState(() => _store = (v ?? '').isEmpty ? null : v),
                  ),
                ),
              ],
            ]),
            SizedBox(
              height: 48,
              child: ListView(scrollDirection: Axis.horizontal, children: [
                Padding(
                  padding: const EdgeInsetsDirectional.only(end: 6),
                  child: ChoiceChip(label: const Text('كل الأقسام'), selected: _cat == null, onSelected: (_) => setState(() => _cat = null)),
                ),
                for (final e in cats.entries)
                  Padding(
                    padding: const EdgeInsetsDirectional.only(end: 6),
                    child: ChoiceChip(
                        label: Text(e.value), selected: _cat == e.key, onSelected: (_) => setState(() => _cat = e.key)),
                  ),
              ]),
            ),
          ]),
        ),
      ),
      if (shown.isEmpty)
        SliverFillRemaining(
          hasScrollBody: false,
          child: LoadState(
              empty: all.isEmpty
                  ? 'لسه مفيش عروض متأكدين منها النهارده. بنراجع الأسعار مرتين في اليوم، ارجع كمان شوية.'
                  : 'مفيش عروض بالفلاتر دي.'),
        )
      else
        SliverPadding(
          padding: const EdgeInsets.all(12),
          sliver: SliverGrid(
            gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                maxCrossAxisExtent: 240, mainAxisExtent: 330, crossAxisSpacing: 10, mainAxisSpacing: 10),
            delegate: SliverChildBuilderDelegate((_, i) => DealCard(shown[i]), childCount: shown.length),
          ),
        ),
      const SliverToBoxAdapter(child: SponsoredBox('deals', spot: 'bottom', padding: EdgeInsets.fromLTRB(12, 12, 12, 16))),
    ]);
  }
}

String _storeOf(Map<String, dynamic> d) => (d['store_name'] ?? d['store'] ?? '').toString();

class _Pick extends StatelessWidget {
  const _Pick({required this.value, required this.items, required this.onChanged});
  final String value;
  final Map<String, String> items;
  final ValueChanged<String?> onChanged;

  @override
  Widget build(BuildContext context) {
    return DropdownButtonFormField<String>(
      initialValue: items.containsKey(value) ? value : items.keys.first,
      isExpanded: true,
      isDense: true,
      decoration: InputDecoration(
        isDense: true,
        contentPadding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
        border: OutlineInputBorder(borderRadius: BorderRadius.circular(12)),
      ),
      items: [for (final e in items.entries) DropdownMenuItem(value: e.key, child: Text(e.value, overflow: TextOverflow.ellipsis))],
      onChanged: onChanged,
    );
  }
}

class DealCard extends StatelessWidget {
  const DealCard(this.d, {super.key, this.direct = false});
  final Map<String, dynamic> d;

  /// The store's own picture first (the home strip: kept off our server's small monthly bandwidth).
  final bool direct;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final price = asNum(d['price']) ?? 0;
    final was = asNum(d['was']) ?? 0;
    final sure = d['proven'] == true;
    final ours = d['was_from'] == 'ours';
    final real = d['sure'] is Map;
    final good = real || d['real'] == true || d['kind'] == 'drop';
    final days = real
        ? (((asNum((d['sure'] as Map)['dropped']) ?? 0) - (asNum((d['sure'] as Map)['since']) ?? 0)) / 86400).round()
        : 0;
    final why = real
        ? '💯 عرض حقيقي: شفناه بنفسنا بـ ${money(was)} أو أكتر في نفس الصفحة ${arNum(days)} يوم قبل ما ينزل'
        : ours
        ? 'أرخص سعر ليه في ٣٠ يوم (كان ${money(was)} عندنا)'
        : d['kind'] == 'drop'
            ? 'أرخص سعر ليه في ٣٠ يوم'
            : d['real'] == true
                ? 'خصم حقيقي: أقل من سعره في آخر ٣٠ يوم'
                : sure
                    ? 'المتجر كاتب سعره قبل الخصم وشفناه بيطلبه'
                    : 'المتجر بيقول خصم ${pct(asNum(d['pct']) ?? 0)} (من سعر ماشفناهوش)';
    final url = d['url']?.toString() ?? '';
    return Card(
      elevation: 0,
      margin: EdgeInsets.zero,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16), side: BorderSide(color: cs.outlineVariant)),
      clipBehavior: Clip.antiAlias,
      child: InkWell(
        onTap: url.startsWith('http')
            ? () => openLink(context, Uri.parse('$apiBase/go').replace(queryParameters: {'u': url, 'src': 'app-deals'}).toString())
            : null,
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          Stack(children: [
            Container(
              color: Colors.white,
              height: 140,
              alignment: Alignment.center,
              child: StoreImage(d['image']?.toString(), size: 130, direct: direct),
            ),
            if (sure && (asNum(d['pct']) ?? 0) > 0)
              PositionedDirectional(
                top: 8,
                start: 8,
                child: Badge2('خصم ${pct(asNum(d['pct'])!)}', kind: BadgeKind.deal),
              ),
            if (real)
              const PositionedDirectional(top: 8, end: 8, child: Badge2('💯 عرض حقيقي', kind: BadgeKind.ok)),
          ]),
          Expanded(
            child: Padding(
              padding: const EdgeInsets.all(10),
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(d['title']?.toString() ?? '',
                    maxLines: 2, overflow: TextOverflow.ellipsis, style: const TextStyle(fontWeight: FontWeight.w600, fontSize: 13.5)),
                const SizedBox(height: 4),
                PriceText(price, style: TextStyle(fontWeight: FontWeight.w800, fontSize: 17, color: cs.primary)),
                if (!ours && was > price)
                  Text(sure ? money(was) : '${money(was)} حسب المتجر',
                      style: TextStyle(
                          decoration: TextDecoration.lineThrough,
                          fontSize: 12,
                          color: cs.onSurfaceVariant.withValues(alpha: sure ? 1 : .7))),
                if (sure && was - price >= 1)
                  Text('توفّر ${money(was - price)}',
                      style: TextStyle(fontSize: 12, color: Brand.of(context).deal, fontWeight: FontWeight.w600)),
                const SizedBox(height: 2),
                Text('${good ? '✓ ' : ''}$why',
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(fontSize: 11.5, color: good ? cs.primary : cs.onSurfaceVariant)),
                const Spacer(),
                Text(_storeOf(d), style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
              ]),
            ),
          ),
        ]),
      ),
    );
  }
}
