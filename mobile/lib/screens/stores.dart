// The site's store pages in the app (/stores, /stores/<slug>): what our own checks say about each store we follow,
// its checked deals of today and the products where it was the cheapest. Same data as the site (GET /api/stores,
// /api/stores/<slug>): facts we measured, not ratings.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/common.dart';
import '../widgets/sponsored.dart';
import 'deals.dart';
import 'prices.dart';

List<Map<String, dynamic>> _maps(dynamic v) =>
    (v as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();

class StoresScreen extends StatefulWidget {
  const StoresScreen({super.key});

  @override
  State<StoresScreen> createState() => _StoresScreenState();
}

class _StoresScreenState extends State<StoresScreen> {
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
      final d = await Api.instance.stores();
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    final cs = Theme.of(context).colorScheme;
    final stores = _maps(d?['stores']);
    return Scaffold(
      appBar: AppBar(title: const Text('المتاجر وأسعارها'), actions: const [ThemeButton()]),
      body: d == null
          ? LoadState(error: _error, onRetry: _load)
          : RefreshIndicator(
              onRefresh: _load,
              child: ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
                Text('كل متجر بنتابعه: عروضه النهارده، وكان الأرخص في كام منتج. الأرقام من فحصنا لصفحات المتاجر نفسها، '
                    'مش تقييمات ولا رأي.',
                    style: TextStyle(color: cs.onSurfaceVariant, height: 1.5, fontSize: 13.5)),
                const SizedBox(height: 12),
                if (stores.isEmpty) const LoadState(empty: 'لسه بنجمع الأسعار. ارجع كمان شوية.'),
                for (final s in stores)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Card(
                      child: ListTile(
                        contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
                        title: Text(s['name']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w700)),
                        subtitle: Text(_maps0(s['facts']).join('، '), style: const TextStyle(height: 1.5)),
                        trailing: const Icon(Icons.chevron_left_rounded),
                        onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
                            builder: (_) => StoreScreen(s['slug'].toString(), s['name']?.toString() ?? ''))),
                      ),
                    ),
                  ),
              ]),
            ),
    );
  }
}

List<String> _maps0(dynamic v) => (v as List? ?? []).map((e) => e.toString()).toList();

/// One store: its numbers, its checked deals of today, and the products where it was the cheapest.
class StoreScreen extends StatefulWidget {
  const StoreScreen(this.slug, this.name, {super.key});
  final String slug, name;

  @override
  State<StoreScreen> createState() => _StoreScreenState();
}

class _StoreScreenState extends State<StoreScreen> {
  Map<String, dynamic>? _d;
  String? _error;
  String _cat = ''; // '' = every kind (the site's /stores/<slug>), else one kind (/stores/<slug>/<kind>)

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final d = await Api.instance.store(widget.slug);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    final cs = Theme.of(context).colorScheme;
    final title = Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800);
    bool kind(Map<String, dynamic> m) => _cat.isEmpty || m['category'] == _cat;
    final deals = _maps(d?['deals']).where(kind).toList();
    final cheap = _maps(d?['cheapest_items']).where(kind).toList();
    final cats = _maps(d?['categories']);
    return Scaffold(
      appBar: AppBar(title: Text('عروض ${widget.name}'), actions: const [ThemeButton()]),
      body: d == null
          ? LoadState(error: _error, onRetry: _load)
          : CustomScrollView(slivers: [
              const SliverToBoxAdapter(child: SponsoredBox('stores')),
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(16, 12, 16, 4),
                sliver: SliverList.list(children: [
                  Text('${_maps0(d['facts']).join('، ')}.', style: TextStyle(color: cs.onSurfaceVariant, height: 1.6)),
                  if (cats.isNotEmpty) ...[
                    const SizedBox(height: 10),
                    SingleChildScrollView(
                      scrollDirection: Axis.horizontal,
                      child: Row(children: [
                        Padding(
                          padding: const EdgeInsetsDirectional.only(end: 6),
                          child: ChoiceChip(label: const Text('الكل'), selected: _cat.isEmpty, onSelected: (_) => setState(() => _cat = '')),
                        ),
                        for (final c in cats)
                          Padding(
                            padding: const EdgeInsetsDirectional.only(end: 6),
                            child: ChoiceChip(
                                label: Text(c['name']?.toString() ?? ''),
                                selected: _cat == c['key'],
                                onSelected: (_) => setState(() => _cat = c['key'].toString())),
                          ),
                      ]),
                    ),
                  ],
                  if (deals.isEmpty && cheap.isEmpty) ...[
                    const SizedBox(height: 20),
                    const LoadState(empty: 'مفيش عروض ولا منتجات أرخص هنا دلوقتي.'),
                  ],
                  if (deals.isNotEmpty) ...[const SizedBox(height: 14), Text('عروضه النهارده', style: title)],
                ]),
              ),
              if (deals.isNotEmpty)
                SliverPadding(
                  padding: const EdgeInsets.all(12),
                  sliver: SliverGrid(
                    gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                        maxCrossAxisExtent: 240, mainAxisExtent: 330, crossAxisSpacing: 10, mainAxisSpacing: 10),
                    delegate: SliverChildBuilderDelegate((_, i) => DealCard(deals[i]), childCount: deals.length),
                  ),
                ),
              if (cheap.isNotEmpty)
                SliverPadding(
                  padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
                  sliver: SliverList.list(children: [
                    Text('منتجات فيه أرخص من باقي المتاجر', style: title),
                    const SizedBox(height: 8),
                    for (final i in cheap)
                      Card(
                        child: ListTile(
                          title: Text(i['name']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
                          subtitle: Text('${money(asNum(i['price']))} هنا، وأرخص مكان تاني ${money(asNum(i['next']))}'),
                          trailing: const Icon(Icons.chevron_left_rounded),
                          onTap: () => openProduct(context, i['slug'].toString(), i['name']?.toString() ?? ''),
                        ),
                      ),
                  ]),
                ),
              const SliverToBoxAdapter(child: SponsoredBox('stores', spot: 'bottom', padding: EdgeInsets.fromLTRB(12, 12, 12, 16))),
            ]),
    );
  }
}
