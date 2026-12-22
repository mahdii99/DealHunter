// Paid spots ("إعلان") on the same places as the site (GET /api/sponsored?place=...): deals, stores, prices, product,
// coupons, brands, guides; at the top of the screen or at its bottom (`spot`, as the owner chose in /admin). Each is
// marked "إعلان", in its own box, no price, and never changes the order of anything else. Title and small line are
// optional: with no title the shop's name is the heading.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import 'common.dart';

class SponsoredBox extends StatefulWidget {
  const SponsoredBox(this.place, {super.key, this.spot = 'top', this.padding = const EdgeInsets.fromLTRB(12, 8, 12, 0)});
  final String place;
  final String spot;
  final EdgeInsets padding;

  @override
  State<SponsoredBox> createState() => _SponsoredBoxState();
}

class _SponsoredBoxState extends State<SponsoredBox> {
  List<Map<String, dynamic>> _items = const [];

  @override
  void initState() {
    super.initState();
    Api.instance.sponsored(widget.place).then((d) {
      final items = (d['items'] as List? ?? [])
          .whereType<Map>()
          .map((m) => m.cast<String, dynamic>())
          .where((i) => (i['spot'] ?? 'top') == widget.spot)
          .toList();
      if (mounted) setState(() => _items = items);
    }).catchError((_) {}); // no spots when it fails: never an error on the page for an ad
  }

  @override
  Widget build(BuildContext context) {
    final top = widget.spot == 'top';
    if (_items.isEmpty) {
      // no ad running here now: how a store can put one in this place (top only)
      return top ? Padding(padding: widget.padding, child: const AdsContact()) : const SizedBox.shrink();
    }
    final cs = Theme.of(context).colorScheme;
    String t(Map<String, dynamic> i, String k) => (i[k] ?? '').toString();
    String pic(Map<String, dynamic> i) {
      final u = t(i, 'image');
      return u.startsWith('/') ? '$apiBase$u' : u; // a photo the owner uploaded is served by our own server
    }

    return Padding(
      padding: widget.padding,
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        for (final i in _items)
          Card(
            elevation: 0,
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14), side: BorderSide(color: cs.outline)),
            child: ListTile(
              leading: ClipRRect(
                  borderRadius: BorderRadius.circular(8),
                  child: Container(color: Colors.white, child: StoreImage(pic(i), size: 48, direct: true))),
              title: Text(t(i, 'title').isEmpty ? t(i, 'store') : t(i, 'title'),
                  style: const TextStyle(fontWeight: FontWeight.w600)),
              subtitle: Text('إعلان${t(i, 'title').isEmpty ? '' : ' · ${t(i, 'store')}'}'
                  '${t(i, 'note').isEmpty ? '' : '\n${t(i, 'note')}'}'),
              isThreeLine: t(i, 'note').isNotEmpty,
              onTap: () => openLink(context, goUrl(t(i, 'url'), q: t(i, 'src').isEmpty ? 'sponsored' : t(i, 'src'))),
            ),
          ),
        if (top) const AdsContact(),
      ]),
    );
  }
}

/// After the ads at the top of a screen (or in their place when none is running), like the site: how a store or
/// brand reaches the owner to put an ad here.
class AdsContact extends StatelessWidget {
  const AdsContact({super.key});
  static const email = 'mmdmahdii99@gmail.com';
  static const phone = '+201099936985';

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    Widget way(IconData icon, String text, String link) => InkWell(
          onTap: () => openLink(context, link),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 4),
            child: Row(mainAxisSize: MainAxisSize.min, children: [
              Icon(icon, size: 16, color: cs.primary),
              const SizedBox(width: 4),
              Text(text, textDirection: TextDirection.ltr, style: TextStyle(fontSize: 13, color: cs.primary)),
            ]),
          ),
        );
    return Padding(
      padding: const EdgeInsets.only(top: 4, bottom: 4),
      child: Wrap(spacing: 12, crossAxisAlignment: WrapCrossAlignment.center, children: [
        Text('📣 عندك متجر أو براند؟ إعلانك ممكن يبقى هنا، كلّمنا:',
            style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant)),
        way(Icons.mail_outline, email, 'mailto:$email'),
        way(Icons.chat_outlined, phone, 'https://wa.me/${phone.substring(1)}'),
      ]),
    );
  }
}
