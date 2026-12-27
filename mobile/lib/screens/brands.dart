// Egyptian local clothing brands in one place, like the site's /brands page (GET /api/brands): every product with its
// price and the sizes for sale, read from the brand's own shop. Filters, a search box that understands "هودي حريمي XL",
// a photo button for look-alike products, and the Instagram-only brands as links without a price.
import 'dart:async';

import 'package:image_picker/image_picker.dart';
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/alerts_bell.dart';
import '../widgets/common.dart';
import '../widgets/price.dart';
import '../widgets/sponsored.dart';

/// Set by the chat's "شوف حاجات شبهها" link: the app moves to this tab and shows that photo's look-alike products.
final ValueNotifier<String?> openBrandsLook = ValueNotifier<String?>(null);

const _sorts = {'new': 'كل البراندات بالدور', 'cheap': 'الأرخص', 'dear': 'الأغلى'};

class BrandsScreen extends StatefulWidget {
  const BrandsScreen({super.key});

  @override
  State<BrandsScreen> createState() => _BrandsScreenState();
}

class _BrandsScreenState extends State<BrandsScreen> {
  final _text = TextEditingController();
  final _max = TextEditingController();
  final _scroll = ScrollController();
  bool _showTop = false;
  Map<String, String> _f = {
    'q': '', 'kind': '', 'g': '', 'season': '', 'size': '', 'max': '', 'brand': '', 'sort': 'new', 'look': ''
  };
  Map<String, dynamic>? _d;
  final List<Map<String, dynamic>> _products = [];
  int _page = 1;
  String? _error;
  bool _busy = false;
  bool _photoBusy = false;
  String _photoMsg = '';

  @override
  void initState() {
    super.initState();
    openBrandsLook.addListener(_fromChat);
    _scroll.addListener(() {
      final show = _scroll.hasClients && _scroll.offset > 900;
      if (show != _showTop) setState(() => _showTop = show);
    });
    if (openBrandsLook.value != null) {
      _fromChat();
    } else {
      _load();
    }
  }

  @override
  void dispose() {
    openBrandsLook.removeListener(_fromChat);
    _text.dispose();
    _max.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _fromChat() {
    final look = openBrandsLook.value;
    if (look == null) return;
    openBrandsLook.value = null;
    _text.clear();
    _max.clear();
    _f = {..._f.map((k, _) => MapEntry(k, '')), 'sort': 'new', 'look': look};
    _photoMsg = '';
    _load();
  }

  Future<void> _load({bool more = false, bool again = false}) async {
    final page = more ? _page + 1 : 1;
    setState(() {
      _busy = true;
      _error = null;
      if (!more) {
        _d = null;
        _products.clear();
      }
    });
    try {
      // a next page keeps the first page's shuffled order (each visit shows other brands first)
      final seed = (_d?['seed'] ?? '').toString();
      final d = await Api.instance.brands({..._f, if (page > 1) 'page': '$page', if (page > 1 && seed.isNotEmpty) 'seed': seed});
      if (!mounted) return;
      final got = (d['products'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>());
      setState(() {
        _d = d;
        _page = page;
        _products.addAll(got);
        // what the server understood from the search box ("هودي حريمي XL") shows on the filters
        final applied = (d['filters'] as Map?)?.cast<String, dynamic>() ?? {};
        for (final k in ['kind', 'g', 'season', 'size', 'brand']) {
          _f[k] = applied[k]?.toString() ?? _f[k]!;
        }
      });
    } on ApiError catch (e) {
      // a busy or waking server (429, 5xx, a dropped connection): one quiet try more before saying anything
      if (!again && mounted && (e.status == 429 || e.status == 0 || e.status >= 500)) {
        await Future<void>.delayed(const Duration(seconds: 3));
        if (mounted) return _load(more: more, again: true);
        return;
      }
      if (mounted) setState(() => _error = e.friendly);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  void _set(String key, String value) {
    _f[key] = value;
    _load();
  }

  void _search() {
    FocusScope.of(context).unfocus();
    _f['q'] = _text.text.trim();
    _load();
  }

  void _clear() {
    _text.clear();
    _max.clear();
    _f = _f.map((k, _) => MapEntry(k, k == 'sort' ? 'new' : ''));
    _photoMsg = '';
    _load();
  }

  /// Like the site's "📷 بصورة": the products that look most like the photo; before their fingerprints are ready,
  /// the words the model read from it go in the search box.
  Future<void> _photo() async {
    if (_photoBusy) return;
    final from = await showModalBottomSheet<ImageSource>(
      context: context,
      builder: (ctx) => SafeArea(
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          ListTile(
              leading: const Icon(Icons.photo_camera_outlined),
              title: const Text('صوّر اللبس'),
              onTap: () => Navigator.pop(ctx, ImageSource.camera)),
          ListTile(
              leading: const Icon(Icons.photo_library_outlined),
              title: const Text('اختار صورة أو سكرين شوت'),
              onTap: () => Navigator.pop(ctx, ImageSource.gallery)),
        ]),
      ),
    );
    if (from == null) return;
    try {
      final picked = await ImagePicker().pickImage(source: from, maxWidth: 768, maxHeight: 768, imageQuality: 82);
      if (picked == null) return;
      final bytes = await picked.readAsBytes();
      setState(() {
        _photoBusy = true;
        _photoMsg = 'بشوف الصورة...';
      });
      final d = await Api.instance.photo(bytes, '', look: true);
      if (!mounted) return;
      final look = d['look']?.toString() ?? '';
      if (look.isNotEmpty) {
        _text.clear();
        _f = {..._f, 'q': '', 'look': look};
        _photoMsg = '';
        _load();
      } else if (d['product'] == true && (d['label'] ?? '').toString().isNotEmpty) {
        _photoMsg = 'شايف في الصورة: ${d['label']}';
        _text.text = d['label'].toString();
        _search();
      } else {
        setState(() => _photoMsg = 'مش لاقي منتج واضح في الصورة. صوّره لوحده وقريب، أو اكتب نوعه.');
      }
    } on ApiError catch (e) {
      if (mounted) setState(() => _photoMsg = e.friendly);
    } catch (_) {
      if (mounted) setState(() => _photoMsg = 'مقدرتش أفتح الصورة دي. جرّب صورة تانية.');
    } finally {
      if (mounted) setState(() => _photoBusy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      // the tabs' own Scaffold already makes room for the keyboard: here too left the list a thin strip under the
      // search box while typing (mahdy 2026-12-14)
      resizeToAvoidBottomInset: false,
      appBar: AppBar(
        title: const Text('البراندات المصرية', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: const [ThemeButton(), AlertsBell()],
      ),
      body: _d == null && _error != null
          ? LoadState(error: _error, onRetry: _load)
          : RefreshIndicator(onRefresh: _load, child: _list()),
      floatingActionButton: _showTop
          ? FloatingActionButton.small(
              tooltip: 'ارجع لفوق',
              onPressed: () => _scroll.animateTo(0, duration: const Duration(milliseconds: 400), curve: Curves.easeOut),
              child: const Icon(Icons.arrow_upward),
            )
          : null,
    );
  }

  List<Map<String, dynamic>> _choices(String key) =>
      ((_d?[key] as List?) ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();

  Widget _list() {
    final cs = Theme.of(context).colorScheme;
    final d = _d;
    final look = _f['look']!.isNotEmpty;
    final insta = _choices('instagram');
    final filtered = ['kind', 'g', 'season', 'size', 'brand', 'max', 'q'].any((k) => _f[k]!.isNotEmpty);
    return CustomScrollView(
        controller: _scroll,
        keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
        slivers: [
      const SliverToBoxAdapter(child: SponsoredBox('brands')),
      SliverToBoxAdapter(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 4, 12, 0),
          child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
            if (d != null && !look) _banner(d),
            Row(children: [
              Expanded(
                child: TextField(
                  controller: _text,
                  textInputAction: TextInputAction.search,
                  onSubmitted: (_) => _search(),
                  decoration: InputDecoration(
                    prefixIcon: const Icon(Icons.search),
                    hintText: 'اسم البراند، أو هودي حريمي XL...',
                    filled: true,
                    isDense: true,
                    border: OutlineInputBorder(borderRadius: BorderRadius.circular(24), borderSide: BorderSide.none),
                  ),
                ),
              ),
              const SizedBox(width: 6),
              Badge(
                isLabelVisible: _active > 0,
                label: Text(arNum(_active)),
                child: IconButton.filledTonal(tooltip: 'فلترة وترتيب', onPressed: _filters, icon: const Icon(Icons.tune)),
              ),
              const SizedBox(width: 4),
              IconButton.filledTonal(
                tooltip: 'دوّر بصورة',
                onPressed: _photoBusy ? null : _photo,
                icon: _photoBusy
                    ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2))
                    : const Icon(Icons.photo_camera_outlined),
              ),
            ]),
            if (_photoMsg.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(top: 6),
                child: Text(_photoMsg, style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
              ),
            if (filtered && !look)
              Align(
                alignment: AlignmentDirectional.centerStart,
                child: TextButton.icon(onPressed: _clear, icon: const Icon(Icons.close, size: 18), label: const Text('امسح الفلاتر')),
              ),
            if (look && d?['look_gone'] != true && _products.isNotEmpty)
              _note('📷 دي أقرب المنتجات لصورتك من البراندات المصرية، من الأشبه للأقل. تقدر تختار المقاس أو السعر من فوق.',
                  action: 'ارجع لكل المنتجات'),
            if ((d?['loose'] ?? '').toString().isNotEmpty && _products.isNotEmpty)
              _note('مالقيناش "${d!['loose']}" في أسماء المنتجات، فدي كل اللي يطابق باقي اختياراتك.'),
          ]),
        ),
      ),
      if (d == null)
        const SliverFillRemaining(hasScrollBody: false, child: LoadState())
      else if (_products.isEmpty)
        SliverFillRemaining(
          hasScrollBody: false,
          child: Column(mainAxisAlignment: MainAxisAlignment.center, children: [
            LoadState(
                empty: d['look_gone'] == true
                    ? 'الصورة دي قديمة شوية ومبقتش محفوظة عندنا. دوس على الكاميرا وابعتها تاني.'
                    : look
                        ? 'مفيش حاجة شبه الصورة بالفلاتر دي.'
                        : 'مفيش منتجات بالفلاتر دي دلوقتي.'),
            if (filtered || look) OutlinedButton(onPressed: _clear, child: const Text('ارجع لكل المنتجات')),
          ]),
        )
      else ...[
        SliverPadding(
          padding: const EdgeInsets.all(12),
          sliver: SliverLayoutBuilder(builder: (context, box) {
            final n = (box.crossAxisExtent / 230).ceil().clamp(2, 6);
            final w = (box.crossAxisExtent - 10 * (n - 1)) / n;
            return SliverGrid(
              gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                  crossAxisCount: n, mainAxisExtent: w * 4 / 3 + 132, crossAxisSpacing: 10, mainAxisSpacing: 12),
              delegate: SliverChildBuilderDelegate((_, i) => _BrandCard(_products[i]), childCount: _products.length),
            );
          }),
        ),
        if (d['more'] == true)
          SliverToBoxAdapter(
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12),
              child: OutlinedButton(
                onPressed: _busy ? null : () => _load(more: true),
                child: Text(_busy ? 'بيحمّل...' : 'المنتجات اللي بعدها'),
              ),
            ),
          ),
      ],
      if (d != null && !look)
        SliverToBoxAdapter(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(12, 20, 12, 24),
            child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
              if (insta.isNotEmpty) ...[
                const Text('براندات بتبيع على انستجرام', style: TextStyle(fontWeight: FontWeight.w800, fontSize: 16)),
                Text('الأسعار عندهم في الرسايل غالباً، فبنحط لينك الأكونت بس من غير سعر.',
                    style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
                for (final b in insta)
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    dense: true,
                    leading: const Icon(Icons.storefront_outlined),
                    title: Text(b['name']?.toString() ?? ''),
                    subtitle: Text('@${b['handle']}', textDirection: TextDirection.ltr),
                    onTap: () => openLink(context, 'https://www.instagram.com/${b['handle']}/'),
                  ),
                const SizedBox(height: 16),
              ],
              const _AddBrand(),
            ]),
          ),
        ),
      const SliverToBoxAdapter(child: SponsoredBox('brands', spot: 'bottom', padding: EdgeInsets.fromLTRB(12, 12, 12, 16))),
    ]);
  }

  /// How many filters are on (the filter button's badge).
  int get _active => ['kind', 'g', 'season', 'size', 'brand', 'max'].where((k) => _f[k]!.isNotEmpty).length +
      (_f['sort'] != 'new' ? 1 : 0);

  /// The brands as round avatars to flip through and the kinds as quick chips, on a teal banner (mahdy 2026-12-19:
  /// catch the eye, make shoppers browse more). Same as the site's /brands.
  Widget _banner(Map<String, dynamic> d) {
    final faces = _choices('faces');
    final kinds = _choices('kinds');
    if (faces.isEmpty) return const SizedBox.shrink();
    final total = faces.fold<num>(0, (a, b) => a + (asNum(b['n']) ?? 0));
    Widget face(String v, String name, Widget inner) {
      final on = _f['brand'] == v;
      return GestureDetector(
        onTap: () => _set('brand', on ? '' : v),
        child: SizedBox(
          width: 74,
          child: Column(children: [
            Container(
              width: 64,
              height: 64,
              padding: const EdgeInsets.all(3),
              decoration: BoxDecoration(
                shape: BoxShape.circle,
                color: on ? Colors.white : null,
                gradient: on
                    ? null
                    : const SweepGradient(colors: [Color(0xFFFDBA74), Color(0xFFFB923C), Color(0xFFF472B6), Color(0xFF5EEAD4), Color(0xFFFDBA74)]),
              ),
              child: Container(
                decoration: BoxDecoration(
                    shape: BoxShape.circle, color: Colors.white, border: Border.all(color: const Color(0xFF0F766E), width: 3)),
                clipBehavior: Clip.antiAlias,
                alignment: Alignment.center,
                child: inner,
              ),
            ),
            const SizedBox(height: 4),
            Text(name,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: const TextStyle(color: Colors.white, fontSize: 11.5, fontWeight: FontWeight.w600)),
          ]),
        ),
      );
    }

    Widget initial(String name) => Text(name.isEmpty ? '?' : name.characters.first.toUpperCase(),
        style: const TextStyle(color: Color(0xFF0F766E), fontWeight: FontWeight.w800, fontSize: 20));
    Widget chip(String v, String name) {
      final on = _f['kind'] == v;
      return Padding(
        padding: const EdgeInsetsDirectional.only(end: 6),
        child: Material(
          color: on ? Colors.white : Colors.white.withValues(alpha: .14),
          shape: StadiumBorder(side: BorderSide(color: Colors.white.withValues(alpha: .25))),
          child: InkWell(
            customBorder: const StadiumBorder(),
            onTap: () => _set('kind', v),
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 7),
              child: Text(name,
                  style: TextStyle(
                      color: on ? const Color(0xFF0B5F58) : Colors.white, fontSize: 13, fontWeight: FontWeight.w600)),
            ),
          ),
        ),
      );
    }

    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.fromLTRB(12, 14, 12, 12),
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(22),
        gradient: const LinearGradient(
            begin: AlignmentDirectional.topStart,
            end: AlignmentDirectional.bottomEnd,
            colors: [Color(0xFF14B8A6), Color(0xFF0F766E), Color(0xFF0B3B37)]),
      ),
      child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        Text('${arNum(faces.length)} براند · ${arNum(total)} منتج · السعر والمقاسات من موقع البراند',
            style: const TextStyle(color: Colors.white, fontSize: 12.5, fontWeight: FontWeight.w600)),
        const SizedBox(height: 10),
        SizedBox(
          height: 90,
          child: ListView(scrollDirection: Axis.horizontal, children: [
            face('', 'الكل', const Icon(Icons.auto_awesome, color: Color(0xFF0F766E))),
            for (final b in faces)
              face(
                  b['v'].toString(),
                  b['name'].toString(),
                  (b['image'] ?? '').toString().startsWith('http')
                      ? Image.network(b['image'].toString(),
                          width: 52,
                          height: 52,
                          cacheWidth: 160,
                          fit: BoxFit.cover,
                          errorBuilder: (_, _, _) => initial(b['name'].toString()))
                      : initial(b['name'].toString())),
          ]),
        ),
        SizedBox(
          height: 36,
          child: ListView(scrollDirection: Axis.horizontal, children: [
            chip('', 'كله'),
            for (final k in kinds.take(14)) chip(k['v'].toString(), k['name'].toString().replaceAll(RegExp(r'\s*\(\d+\)$'), '')),
          ]),
        ),
      ]),
    );
  }

  /// Kind, for whom, season, size, brand, sort and top price: one sheet behind the filter button, so the products
  /// start right under the search box.
  Future<void> _filters() => showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        builder: (c) => SafeArea(
          child: Padding(
            padding: EdgeInsets.fromLTRB(16, 0, 16, 16 + MediaQuery.viewInsetsOf(c).bottom),
            child: Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.stretch, children: [
              const Text('فلترة وترتيب', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 17)),
              const SizedBox(height: 12),
              Row(children: [
                Expanded(child: _pick('kind', 'كل الأنواع', _choices('kinds'))),
                const SizedBox(width: 8),
                Expanded(child: _pick('g', 'الكل', _choices('genders'))),
              ]),
              const SizedBox(height: 8),
              Row(children: [
                Expanded(child: _pick('season', 'صيفي وشتوي', _choices('seasons'))),
                const SizedBox(width: 8),
                Expanded(child: _pick('size', 'أي مقاس', _choices('sizes'))),
              ]),
              const SizedBox(height: 8),
              _pick('brand', 'كل البراندات', [
                for (final b in _choices('brands')) {'v': b['v'], 'name': '${b['name']} (${arNum(asNum(b['n']) ?? 0)})'}
              ]),
              const SizedBox(height: 8),
              Row(children: [
                Expanded(
                  child: _pick('sort', '', [
                    for (final e in _sorts.entries) {'v': e.key, 'name': e.value}
                  ]),
                ),
                const SizedBox(width: 8),
                Expanded(
                  child: TextField(
                    controller: _max,
                    keyboardType: TextInputType.number,
                    textInputAction: TextInputAction.search,
                    onSubmitted: (v) => _set('max', RegExp(r'^\d{2,6}$').hasMatch(v.trim()) ? v.trim() : ''),
                    decoration: const InputDecoration(hintText: 'أقصى سعر', isDense: true),
                  ),
                ),
              ]),
              const SizedBox(height: 14),
              Row(children: [
                Expanded(
                  child: OutlinedButton(
                      onPressed: () {
                        Navigator.pop(c);
                        _clear();
                      },
                      child: const Text('امسح الفلاتر')),
                ),
                const SizedBox(width: 8),
                Expanded(
                  child: FilledButton(
                      onPressed: () {
                        final v = _max.text.trim();
                        if (v != _f['max'] && (v.isEmpty || RegExp(r'^\d{2,6}$').hasMatch(v))) _set('max', v);
                        Navigator.pop(c);
                      },
                      child: const Text('اعرض المنتجات')),
                ),
              ]),
            ]),
          ),
        ),
      );

  Widget _note(String text, {String? action}) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      margin: const EdgeInsets.only(top: 8),
      padding: const EdgeInsets.all(10),
      decoration: BoxDecoration(color: cs.surfaceContainerHighest, borderRadius: BorderRadius.circular(12)),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text(text, style: const TextStyle(fontSize: 13)),
        if (action != null)
          TextButton(onPressed: _clear, style: TextButton.styleFrom(padding: EdgeInsets.zero), child: Text(action)),
      ]),
    );
  }

  Widget _pick(String key, String all, List<Map<String, dynamic>> choices) {
    final items = <String, String>{
      if (all.isNotEmpty) '': all,
      for (final c in choices) c['v'].toString(): c['name'].toString(),
    };
    final value = _f[key]!;
    if (value.isNotEmpty && !items.containsKey(value)) items[value] = value; // picked from the search box
    return DropdownButtonFormField<String>(
      key: ValueKey('$key:$value:${items.length}'),
      initialValue: items.containsKey(value) ? value : items.keys.first,
      isExpanded: true,
      isDense: true,
      decoration: InputDecoration(
        isDense: true,
        contentPadding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
        border: OutlineInputBorder(borderRadius: BorderRadius.circular(12)),
      ),
      items: [
        for (final e in items.entries) DropdownMenuItem(value: e.key, child: Text(e.value, overflow: TextOverflow.ellipsis))
      ],
      onChanged: (v) => _set(key, v ?? ''),
    );
  }
}

class _BrandCard extends StatelessWidget {
  const _BrandCard(this.p);
  final Map<String, dynamic> p;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final price = asNum(p['price']) ?? 0;
    final old = asNum(p['old_price']);
    final drop = p['drop'] is Map ? (p['drop'] as Map).cast<String, dynamic>() : null;
    final sizes = (p['sizes'] as List? ?? []).map((e) => e.toString()).toList();
    final every = (p['every'] as List? ?? []).map((e) => e.toString()).toList();
    final url = p['url']?.toString() ?? '';
    final off = old != null && old > price ? (100 * (1 - price / old)).round() : 0;
    // orange: a drop we measured; dark: the brand's own crossed-out price (its word, not ours)
    final flag = drop != null ? '-${arNum(asNum(drop['pct']) ?? 0)}٪' : off >= 5 ? '-${arNum(off)}٪' : '';
    return Card(
      child: InkWell(
        onTap: url.startsWith('http')
            ? () => openLink(context, Uri.parse('$apiBase/go').replace(queryParameters: {'u': url, 'src': 'app-brands'}).toString())
            : null,
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          AspectRatio(
            aspectRatio: 3 / 4,
            child: Stack(fit: StackFit.expand, children: [
              Container(color: cs.surfaceContainerHigh, child: _Photo(p['image']?.toString())),
              if ((p['brand'] ?? '').toString().isNotEmpty)
                PositionedDirectional(
                  start: 8,
                  bottom: 8,
                  end: 8,
                  child: Align(
                    alignment: AlignmentDirectional.centerStart,
                    child: Container(
                      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 3),
                      decoration: BoxDecoration(
                        color: Colors.white.withValues(alpha: .93),
                        borderRadius: BorderRadius.circular(20),
                        boxShadow: const [BoxShadow(color: Color(0x26000000), blurRadius: 8, offset: Offset(0, 2))],
                      ),
                      child: Text(p['brand'].toString(),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(fontSize: 12, fontWeight: FontWeight.w700, color: Color(0xFF0B5F58))),
                    ),
                  ),
                ),
              if (flag.isNotEmpty)
                PositionedDirectional(
                  top: 8,
                  end: 8,
                  child: Container(
                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                    decoration: BoxDecoration(
                        color: drop != null ? const Color(0xFFC2410C) : const Color(0xB30F1F1C),
                        borderRadius: BorderRadius.circular(20)),
                    child: Text(flag, style: const TextStyle(color: Colors.white, fontSize: 12, fontWeight: FontWeight.w700)),
                  ),
                ),
            ]),
          ),
          Expanded(
            child: Padding(
              padding: const EdgeInsets.fromLTRB(10, 8, 10, 8),
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(p['title']?.toString() ?? '',
                    maxLines: 2, overflow: TextOverflow.ellipsis, style: const TextStyle(fontWeight: FontWeight.w500, fontSize: 13.5)),
                const SizedBox(height: 2),
                Row(children: [
                  PriceText(price, style: TextStyle(fontWeight: FontWeight.w700, fontSize: 17, color: cs.onSurface)),
                  if (drop == null && old != null && old > price) ...[
                    const SizedBox(width: 6),
                    Flexible(
                      child: Text(money(old),
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                              decoration: TextDecoration.lineThrough, fontSize: 12, color: cs.onSurfaceVariant.withValues(alpha: .7))),
                    ),
                  ],
                ]),
                if (drop != null)
                  Text('أقل سعر شفناه في ٣٠ يوم',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(fontSize: 11.5, color: Brand.of(context).deal, fontWeight: FontWeight.w600)),
                const SizedBox(height: 4),
                if (sizes.isNotEmpty)
                  Wrap(spacing: 4, runSpacing: 4, clipBehavior: Clip.hardEdge, children: [
                    for (final z in sizes.take(5)) _SizeChip(z),
                    if (sizes.length > 5) _SizeChip('+${arNum(sizes.length - 5)}', faded: true),
                  ])
                else if (every.isNotEmpty)
                  Text('بييجي ${every.take(6).join(' · ')}، اتأكد من مقاسك',
                      maxLines: 2, overflow: TextOverflow.ellipsis, style: TextStyle(fontSize: 11.5, color: cs.onSurfaceVariant)),
                const Spacer(),
                Text('✓ من موقع البراند ${ago(DateTime.now().millisecondsSinceEpoch / 1000 - (asNum(p['hours']) ?? 1) * 3600)}',
                    maxLines: 1, overflow: TextOverflow.ellipsis, style: TextStyle(fontSize: 11, color: cs.onSurfaceVariant)),
              ]),
            ),
          ),
        ]),
      ),
    );
  }
}

/// A product photo filling its box (clothes look best cropped to the frame). Shopify pictures come at card size from
/// the shop; other shops' pictures through the free wsrv.nl resizer, which sometimes takes 20 s or more and never
/// fails (live 2026-12-23: blank cards). So: the given picture, and for a resized one after [_wait] without a
/// picture the shop's own one straight from the shop, then our copy (our server's bandwidth is small), then an icon.
class _Photo extends StatefulWidget {
  const _Photo(this.url);
  final String? url;

  @override
  State<_Photo> createState() => _PhotoState();
}

const _resizer = 'https://wsrv.nl/?url=';
const _wait = Duration(seconds: 6);

/// The shop's own picture behind a resized address (as app/brands.original_image).
String shopImage(String u) {
  if (!u.startsWith(_resizer)) return u;
  return Uri.parse(u).queryParameters['url'] ?? u;
}

class _PhotoState extends State<_Photo> {
  int _try = 0;
  Timer? _timer;
  bool _shown = false;

  List<String> _steps(String u) {
    final shop = shopImage(u);
    return shop == u ? [u, imgUrl(u)] : [u, shop, imgUrl(shop)];
  }

  void _next() {
    _timer?.cancel();
    _timer = null;
    if (mounted) setState(() => _try++);
  }

  @override
  void didUpdateWidget(_Photo old) {
    super.didUpdateWidget(old);
    if (old.url != widget.url) {
      _timer?.cancel();
      _timer = null;
      _try = 0;
      _shown = false;
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final u = widget.url ?? '';
    final icon = Center(child: Icon(Icons.checkroom_outlined, size: 40, color: Theme.of(context).colorScheme.onSurfaceVariant));
    final steps = _steps(u);
    if (!u.startsWith('http') || _try >= steps.length) return icon;
    final src = steps[_try];
    if (src.startsWith(_resizer) && !_shown && _timer == null) _timer = Timer(_wait, _next);
    return LayoutBuilder(
      builder: (context, box) => Image.network(
        src,
        key: ValueKey(src),
        fit: BoxFit.cover,
        cacheWidth: (box.maxWidth * MediaQuery.devicePixelRatioOf(context)).round().clamp(120, 900),
        frameBuilder: (context, child, frame, _) {
          if (frame != null && !_shown) {
            _shown = true;
            _timer?.cancel();
            _timer = null;
          }
          return child;
        },
        errorBuilder: (_, _, _) {
          WidgetsBinding.instance.addPostFrameCallback((_) => _next());
          return icon;
        },
      ),
    );
  }
}

class _SizeChip extends StatelessWidget {
  const _SizeChip(this.text, {this.faded = false});
  final String text;
  final bool faded;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
      decoration: BoxDecoration(borderRadius: BorderRadius.circular(7), border: Border.all(color: cs.outline)),
      child: Text(text,
          style: TextStyle(fontSize: 11, fontWeight: FontWeight.w600, color: faded ? cs.onSurfaceVariant : cs.onSurface)),
    );
  }
}

/// "عندك براند أو تعرف براند مصري؟": the same form as the site's.
class _AddBrand extends StatefulWidget {
  const _AddBrand();

  @override
  State<_AddBrand> createState() => _AddBrandState();
}

class _AddBrandState extends State<_AddBrand> {
  final _link = TextEditingController();
  final _name = TextEditingController();
  String _msg = '';
  bool _busy = false;

  @override
  void dispose() {
    _link.dispose();
    _name.dispose();
    super.dispose();
  }

  Future<void> _send() async {
    final link = _link.text.trim();
    if (link.length < 3 || _busy) return;
    setState(() {
      _busy = true;
      _msg = '...';
    });
    try {
      final d = await Api.instance.addBrand(link, _name.text.trim());
      _link.clear();
      _name.clear();
      _msg = d['kind'] == 'instagram'
          ? 'شكراً! هنراجع الأكونت ونضيفه قريب.'
          : 'شكراً! هنقرا الموقع في المراجعة الجاية (مرتين في اليوم)، ولو بيبيع لبس في مصر هيظهر هنا.';
    } on ApiError catch (e) {
      _msg = e.message.isNotEmpty ? e.message : e.friendly;
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final deco = InputDecoration(isDense: true, border: OutlineInputBorder(borderRadius: BorderRadius.circular(12)));
    return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      const Text('عندك براند أو تعرف براند مصري؟', style: TextStyle(fontWeight: FontWeight.w800, fontSize: 16)),
      const SizedBox(height: 8),
      TextField(
          controller: _link,
          textDirection: TextDirection.ltr,
          keyboardType: TextInputType.url,
          decoration: deco.copyWith(hintText: 'لينك الموقع أو الانستجرام')),
      const SizedBox(height: 8),
      TextField(controller: _name, decoration: deco.copyWith(hintText: 'اسم البراند')),
      const SizedBox(height: 8),
      FilledButton(onPressed: _busy ? null : _send, child: const Text('ضيفه')),
      if (_msg.isNotEmpty) Padding(padding: const EdgeInsets.only(top: 6), child: Text(_msg)),
    ]);
  }
}
