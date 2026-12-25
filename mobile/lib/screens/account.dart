// The shopper's account: Google sign-in (same account as the site), price alerts, followed products, saved chats.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../session.dart';
import '../theme.dart';
import '../widgets/alerts_bell.dart';
import '../widgets/common.dart';
import '../widgets/price.dart';
import 'info.dart';
import 'interests.dart';
import '../notify.dart';
import 'search.dart';

class AccountScreen extends StatefulWidget {
  const AccountScreen({super.key, required this.openSearch});
  final VoidCallback openSearch;

  @override
  State<AccountScreen> createState() => _AccountScreenState();
}

class _AccountScreenState extends State<AccountScreen> {
  final _s = Session.instance;
  bool _busy = false;

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: _s,
      builder: (context, _) => _s.signedIn ? _signedIn() : _signedOut(),
    );
  }

  Widget _signedOut() {
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(
        title: const Text('حسابي', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: [IconButton(tooltip: 'المظهر', icon: const Icon(Icons.palette_outlined), onPressed: () => pickTheme(context))],
      ),
      body: ListView(padding: const EdgeInsets.all(24), children: [
        Icon(Icons.notifications_active_outlined, size: 56, color: cs.primary),
        const SizedBox(height: 16),
        Text('سجّل دخولك عشان نبلغك لما السعر ينزل',
            textAlign: TextAlign.center, style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 8),
        Text('تابع سعر أي منتج من نتايج البحث، وهنبلغك أول ما ينزل. ومحادثاتك بتتحفظ وتلاقيها على الموقع كمان.',
            textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
        const SizedBox(height: 24),
        FilledButton.icon(
          onPressed: _busy || !_s.signInOn
              ? null
              : () async {
                  setState(() => _busy = true);
                  final err = await _s.signIn();
                  if (!mounted) return;
                  setState(() => _busy = false);
                  if (err != null && context.mounted) {
                    showDialog<void>(
                      context: context,
                      builder: (c) => AlertDialog(
                        content: SelectableText(err),
                        actions: [TextButton(onPressed: () => Navigator.pop(c), child: const Text('تمام'))],
                      ),
                    );
                  }
                },
          icon: _busy
              ? const SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2))
              : const Icon(Icons.login_rounded),
          label: const Text('سجّل الدخول بجوجل'),
          style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
        ),
        if (_s.waitingBrowser) ...[
          const SizedBox(height: 12),
          Text('كمّل تسجيل الدخول في الصفحة اللي اتفتحت، وبعدين ارجع هنا.',
              textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant)),
          TextButton(onPressed: _s.cancelSignIn, child: const Text('إلغاء')),
        ],
        const SizedBox(height: 28),
        Text('محفوظاتك', style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 8),
        const SavedList(shrink: true),
        const SizedBox(height: 20),
        const _MoreLinks(),
      ]),
    );
  }

  Widget _signedIn() {
    final u = _s.user!;
    return DefaultTabController(
      length: 4,
      child: Scaffold(
        appBar: AppBar(
          title: Text(u['name']?.toString() ?? 'حسابي', style: const TextStyle(fontWeight: FontWeight.w800)),
          actions: [
            const ThemeButton(),
            PopupMenuButton<String>(
              onSelected: (v) async {
                if (v == 'out') await _s.signOut();
                if (v == 'privacy' && mounted) openLink(context, '$apiBase/privacy');
                if (v == 'about' && mounted) _push(const AboutScreen());
                if (v == 'feedback' && mounted) _push(const FeedbackScreen());
                if (v == 'delete') await _deleteAccount();
                if (v == 'theme' && mounted) await pickTheme(context);
                if (v == 'interests' && mounted) _push(const InterestsScreen());
              },
              itemBuilder: (_) => const [
                PopupMenuItem(value: 'interests', child: Text('اهتماماتي: الأقسام اللي بتتابع عروضها')),
                PopupMenuItem(value: 'theme', child: Text('المظهر: فاتح أو غامق')),
                PopupMenuItem(value: 'out', child: Text('تسجيل الخروج')),
                PopupMenuItem(value: 'feedback', child: Text('الشكاوى والمقترحات')),
                PopupMenuItem(value: 'about', child: Text('عن Catchna')),
                PopupMenuItem(value: 'privacy', child: Text('سياسة الخصوصية')),
                PopupMenuItem(value: 'delete', child: Text('امسح حسابي')),
              ],
            ),
          ],
          bottom: TabBar(isScrollable: true, tabAlignment: TabAlignment.start, tabs: [
            Tab(text: _s.unseen > 0 ? 'التنبيهات (${arNum(_s.unseen)})' : 'التنبيهات'),
            const Tab(text: 'بتتابع سعرهم'),
            const Tab(text: 'محادثاتي'),
            const Tab(text: 'محفوظاتي'),
          ]),
        ),
        body: TabBarView(children: [
          const AlertsList(),
          const _Watches(),
          _Chats(openSearch: widget.openSearch),
          const SavedList(),
        ]),
      ),
    );
  }

  void _push(Widget w) => Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => w));

  Future<void> _deleteAccount() async {
    final yes = await showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('تمسح حسابك؟'),
        content: const Text('هنمسح حسابك والمنتجات اللي بتتابعها ومحادثاتك المحفوظة. مش هينفع ترجعهم تاني.'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('لا')),
          FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('امسح')),
        ],
      ),
    );
    if (yes != true) return;
    try {
      await Api.instance.delete('/api/me');
      await _s.signOut();
      if (mounted) toast(context, 'اتمسح حسابك.');
    } on ApiError catch (e) {
      if (mounted) toast(context, e.friendly);
    }
  }
}

/// Loads a list once, with pull-to-refresh, a retry and an empty message.
class _Loaded extends StatefulWidget {
  const _Loaded({required this.load, required this.item, required this.empty});
  final Future<List<dynamic>> Function() load;
  final Widget Function(BuildContext, Map<String, dynamic>, VoidCallback reload) item;
  final String empty;

  @override
  State<_Loaded> createState() => _LoadedState();
}

class _LoadedState extends State<_Loaded> {
  List<Map<String, dynamic>>? _list;
  String? _error;

  @override
  void initState() {
    super.initState();
    _reload();
  }

  Future<void> _reload() async {
    try {
      final l = await widget.load();
      if (mounted) setState(() => _list = l.whereType<Map>().map((m) => m.cast<String, dynamic>()).toList());
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final l = _list;
    if (l == null) {
      return LoadState(
          error: _error,
          onRetry: () {
            setState(() => _error = null);
            _reload();
          });
    }
    return RefreshIndicator(
      onRefresh: _reload,
      child: l.isEmpty
          ? ListView(children: [const SizedBox(height: 100), LoadState(empty: widget.empty)])
          : ListView.separated(
              itemCount: l.length,
              separatorBuilder: (_, _) => const Divider(height: 1),
              itemBuilder: (c, i) => widget.item(c, l[i], _reload),
            ),
    );
  }
}

/// The alerts list: in the account's first tab and behind the bell on every main screen.
class AlertsList extends StatelessWidget {
  const AlertsList({super.key});

  @override
  Widget build(BuildContext context) {
    return _Loaded(
      empty: 'مفيش تنبيهات لسه. تابع سعر أي منتج وهنبلغك هنا أول ما ينزل.',
      load: () async {
        final d = await Api.instance.notifications();
        PhoneAlerts.markShown(d['notifications'] as List? ?? const []);  // read here: never rings later
        if ((d['unseen'] as num? ?? 0) > 0) {
          Api.instance.notificationsSeen().then((_) => Session.instance.seen()).catchError((_) {});
        }
        return d['notifications'] as List? ?? [];
      },
      item: (c, n, _) => (n['deals'] as List? ?? const []).isNotEmpty ? AlertCards(n) : ListTile(
        leading: Icon(
            n['kind'] == 'price_drop'
                ? Icons.trending_down_rounded
                : n['kind'] == 'deal'
                    ? Icons.local_offer_outlined
                    : Icons.info_outline,
            color: n['seen'] == true ? null : Theme.of(c).colorScheme.primary),
        title: Text(n['title']?.toString() ?? '', style: TextStyle(fontWeight: n['seen'] == true ? null : FontWeight.w700)),
        subtitle: Text([n['body'], ago(asNum(n['created_at']))].where((x) => x != null && '$x'.isNotEmpty).join('\n')),
        isThreeLine: (n['body'] ?? '').toString().isNotEmpty,
        onTap: (n['url'] ?? '').toString().startsWith('http')
            ? () => openLink(c, goUrl(n['url'].toString(), q: 'alert'))
            : (n['url'] ?? '').toString().startsWith('/deals')
                ? () {
                    // a deals message (app/interests.py): the deals tab
                    Navigator.of(c).popUntil((r) => r.isFirst);
                    goToTab.value = 1;
                  }
                : null,
      ),
    );
  }
}

/// A deals or price-drop alert: one card per product it names, each opening its own page (as in the site's list).
class AlertCards extends StatelessWidget {
  const AlertCards(this.n, {super.key});
  final Map n;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final brand = Brand.of(context);
    final small = TextStyle(fontSize: 12, color: cs.onSurfaceVariant);
    final drop = n['kind'] == 'price_drop';
    void allDeals() {
      Navigator.of(context).popUntil((r) => r.isFirst);
      goToTab.value = 1;
    }

    Widget card(Map d) {
      final url = (d['url'] ?? '').toString(), was = asNum(d['was']), pct = asNum(d['pct']);
      final image = d['image']?.toString();
      return Card(
        margin: const EdgeInsets.only(bottom: 8),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: url.startsWith('http') ? () => openLink(context, goUrl(url, q: 'alert')) : allDeals,
          child: Padding(
            padding: const EdgeInsets.all(10),
            child: Row(children: [
              if (image != null) ...[
                ClipRRect(
                  borderRadius: BorderRadius.circular(8),
                  child: Container(color: Colors.white, child: StoreImage(image, size: 64)),
                ),
                const SizedBox(width: 12),
              ],
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(d['title']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
                  const SizedBox(height: 4),
                  Wrap(spacing: 8, runSpacing: 4, crossAxisAlignment: WrapCrossAlignment.center, children: [
                    PriceText(asNum(d['price']), style: TextStyle(fontSize: 17, fontWeight: FontWeight.w700, color: brand.deal)),
                    if (was != null) Text(money(was), style: small.copyWith(decoration: TextDecoration.lineThrough)),
                    if (pct != null) Badge2('خصم ${arNum(pct)}%', kind: BadgeKind.deal),
                  ]),
                  const SizedBox(height: 4),
                  Text([d['store'], d['note']].where((x) => x != null && '$x'.isNotEmpty).join(' · '), style: small),
                ]),
              ),
            ]),
          ),
        ),
      );
    }

    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 14, 16, 10),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text(drop ? 'منتج بتتابعه سعره نزل' : n['title']?.toString() ?? '',
            style: TextStyle(fontWeight: FontWeight.w700, color: n['seen'] == true ? null : cs.primary)),
        const SizedBox(height: 10),
        for (final d in (n['deals'] as List).whereType<Map>()) card(d),
        Text('الأسعار وقت الإشعار وممكن تكون اتغيرت · ${ago(asNum(n['created_at']))}', style: small),
        if (!drop) Center(child: TextButton(onPressed: allDeals, child: const Text('شوف كل العروض'))),
      ]),
    );
  }
}

class _Watches extends StatelessWidget {
  const _Watches();

  @override
  Widget build(BuildContext context) {
    return _Loaded(
      empty: 'مش بتتابع سعر أي منتج. دوس «تابع السعر» تحت أي نتيجة.',
      load: Api.instance.watches,
      item: (c, w, reload) {
        final now = asNum(w['price']), first = asNum(w['first_price']);
        return ListTile(
          leading: ClipRRect(
            borderRadius: BorderRadius.circular(8),
            child: Container(color: Colors.white, child: StoreImage(w['image']?.toString(), size: 52)),
          ),
          title: Text(w['title']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
          subtitle: Text([
            w['store'],
            if (now != null) 'آخر سعر ${money(now)}',
            if (first != null && now != null && now < first) 'نزل من ${money(first)}',
            if ((w['wanted'] ?? '').toString().isNotEmpty) w['wanted'],
          ].where((x) => x != null && '$x'.isNotEmpty).join('، ')),
          onTap: () => openLink(c, goUrl(w['url'].toString(), q: 'watch')),
          trailing: IconButton(
            tooltip: 'وقّف المتابعة',
            icon: const Icon(Icons.notifications_off_outlined),
            onPressed: () async {
              try {
                await Api.instance.unfollow((w['id'] as num).toInt());
                await Session.instance.loadWatches();
                reload();
              } on ApiError catch (e) {
                if (c.mounted) toast(c, e.friendly);
              }
            },
          ),
        );
      },
    );
  }
}

class _Chats extends StatelessWidget {
  const _Chats({required this.openSearch});
  final VoidCallback openSearch;

  @override
  Widget build(BuildContext context) {
    return _Loaded(
      empty: 'مفيش محادثات محفوظة لسه.',
      load: Api.instance.chats,
      item: (c, chat, reload) => ListTile(
        leading: const Icon(Icons.chat_bubble_outline),
        title: Text(chat['title']?.toString() ?? '', maxLines: 1, overflow: TextOverflow.ellipsis),
        subtitle: Text(ago(asNum(chat['updated_at']))),
        onTap: () async {
          try {
            final full = await Api.instance.chat(chat['id'].toString());
            ChatController.instance.open(chat['id'].toString(), (full['data'] as Map).cast<String, dynamic>());
            openSearch();
          } on ApiError catch (e) {
            if (c.mounted) toast(c, e.friendly);
          }
        },
        trailing: IconButton(
          tooltip: 'امسحها',
          icon: const Icon(Icons.delete_outline),
          onPressed: () async {
            try {
              await Api.instance.deleteChat(chat['id'].toString());
              reload();
            } on ApiError catch (e) {
              if (c.mounted) toast(c, e.friendly);
            }
          },
        ),
      ),
    );
  }
}

/// The site's footer pages: the feedback box, about, privacy and terms.
class _MoreLinks extends StatelessWidget {
  const _MoreLinks();

  @override
  Widget build(BuildContext context) {
    void push(Widget w) => Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => w));
    return Card(
      child: Column(children: [
        ListTile(
          leading: const Icon(Icons.chat_bubble_outline_rounded),
          title: const Text('الشكاوى والمقترحات'),
          trailing: const Icon(Icons.chevron_left_rounded),
          onTap: () => push(const FeedbackScreen()),
        ),
        const Divider(height: 1),
        ListTile(
          leading: const Icon(Icons.info_outline_rounded),
          title: const Text('عن Catchna'),
          trailing: const Icon(Icons.chevron_left_rounded),
          onTap: () => push(const AboutScreen()),
        ),
        const Divider(height: 1),
        ListTile(
          leading: const Icon(Icons.privacy_tip_outlined),
          title: const Text('سياسة الخصوصية'),
          trailing: const Icon(Icons.open_in_new_rounded, size: 18),
          onTap: () => openLink(context, '$apiBase/privacy'),
        ),
      ]),
    );
  }
}
