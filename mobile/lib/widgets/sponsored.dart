// Paid spots ("إعلان") on the same places as the site (GET /api/sponsored?place=...): deals, stores, prices, product,
// coupons, brands, guides; at the top of the screen or at its bottom (`spot`, as the owner chose in /admin). Each is
// marked "إعلان", in its own box, no price, and never changes the order of anything else. Title and small line are
// optional: with no title the shop's name is the heading.
// Looks like the site's "brand spotlight": a picture stage, the shop's words and one "visit" button; one ad is a full
// card, more slide sideways. Under the top ads (or in their place when none is running) stores see how to reach us.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../theme.dart';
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
  bool _loaded = false;

  @override
  void initState() {
    super.initState();
    Api.instance.sponsored(widget.place).then((d) {
      final items = (d['items'] as List? ?? [])
          .whereType<Map>()
          .map((m) => m.cast<String, dynamic>())
          .where((i) => (i['spot'] ?? 'top') == widget.spot)
          .toList();
      if (mounted) {
        setState(() {
          _items = items;
          _loaded = true;
        });
      }
    }).catchError((_) {
      if (mounted) setState(() => _loaded = true); // no spots when it fails: never an error on the page for an ad
    });
  }

  @override
  Widget build(BuildContext context) {
    final top = widget.spot == 'top';
    if (!_loaded) return const SizedBox.shrink();
    if (_items.isEmpty) {
      // no ad running here now: a "your ad here" slot for stores (top only)
      return top ? Padding(padding: widget.padding, child: const AdsContact()) : const SizedBox.shrink();
    }
    return Padding(
      padding: widget.padding,
      child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        if (_items.length == 1)
          _SpotCard(_items.first)
        else
          SizedBox(
            height: 300,
            child: LayoutBuilder(
              builder: (context, box) => ListView.separated(
                scrollDirection: Axis.horizontal,
                physics: const PageScrollPhysics(parent: BouncingScrollPhysics()),
                itemCount: _items.length,
                separatorBuilder: (_, _) => const SizedBox(width: 10),
                itemBuilder: (_, n) => SizedBox(width: box.maxWidth * .8, child: _SpotCard(_items[n])),
              ),
            ),
          ),
        if (top) const AdsContact(slim: true),
      ]),
    );
  }
}

class _SpotCard extends StatelessWidget {
  const _SpotCard(this.i);
  final Map<String, dynamic> i;

  String t(String k) => (i[k] ?? '').toString();

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final brand = Brand.of(context);
    final store = t('store'), title = t('title'), note = t('note');
    final pic = t('image').startsWith('/') ? '$apiBase${t('image')}' : t('image'); // an uploaded photo: our server
    void open() => openLink(context, goUrl(t('url'), q: t('src').isEmpty ? 'sponsored' : t('src')));
    return Card(
      elevation: 0,
      margin: EdgeInsets.zero,
      clipBehavior: Clip.antiAlias,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18), side: BorderSide(color: cs.outlineVariant)),
      child: InkWell(
        onTap: open,
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, mainAxisSize: MainAxisSize.min, children: [
          AspectRatio(
            aspectRatio: 16 / 9,
            child: Stack(fit: StackFit.expand, children: [
              DecoratedBox(
                decoration: BoxDecoration(
                  gradient: LinearGradient(
                      begin: Alignment.topRight, end: Alignment.bottomLeft, colors: [brand.soft, cs.surfaceContainerHighest]),
                ),
              ),
              _StagePicture(pic, cover: t('image_from') == 'upload', mark: store.isEmpty ? '?' : store.substring(0, 1)),
              PositionedDirectional(
                top: 10,
                start: 10,
                child: Container(
                  padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 2),
                  decoration: BoxDecoration(color: const Color(0xB80F1F1C), borderRadius: BorderRadius.circular(99)),
                  child: const Text('إعلان', style: TextStyle(color: Colors.white, fontSize: 11.5, fontWeight: FontWeight.w600)),
                ),
              ),
            ]),
          ),
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 10, 14, 12),
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              if (title.isNotEmpty)
                Text(store, style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant, fontWeight: FontWeight.w600)),
              Text(title.isEmpty ? store : title,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w800, height: 1.35)),
              if (note.isNotEmpty)
                Text(note,
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(fontSize: 13.5, color: cs.onSurfaceVariant, height: 1.45)),
              const SizedBox(height: 10),
              FilledButton.icon(
                onPressed: open,
                icon: const Icon(Icons.arrow_back_rounded, size: 18),
                label: Text('زور $store'),
                style: FilledButton.styleFrom(
                    shape: const StadiumBorder(), padding: const EdgeInsets.symmetric(horizontal: 16), minimumSize: const Size(0, 40)),
              ),
            ]),
          ),
        ]),
      ),
    );
  }
}

/// The ad's picture on its stage: an uploaded photo fills it, a brand picture sits inside it; no picture, a broken
/// one or a tiny icon shows the shop's initial instead.
class _StagePicture extends StatelessWidget {
  const _StagePicture(this.url, {required this.cover, required this.mark});
  final String url;
  final bool cover;
  final String mark;

  @override
  Widget build(BuildContext context) {
    final initial = Center(
      child: Text(mark.toUpperCase(),
          style: TextStyle(fontSize: 64, fontWeight: FontWeight.w800, color: Brand.of(context).ink.withValues(alpha: .85))),
    );
    if (!url.startsWith('http')) return initial;
    final image = Image.network(
      url,
      fit: cover ? BoxFit.cover : BoxFit.contain,
      errorBuilder: (_, _, _) => initial,
      frameBuilder: (context, child, frame, _) => frame == null ? initial : child,
    );
    return cover ? image : Padding(padding: const EdgeInsets.all(24), child: image);
  }
}

/// How a store or brand reaches the owner to put an ad here, like the site: a "your ad here" slot in the ads' place
/// when none is running, or one slim line under them.
class AdsContact extends StatelessWidget {
  const AdsContact({super.key, this.slim = false});
  final bool slim;
  static const email = 'mmdmahdii99@gmail.com';
  static const phone = '+201099936985';

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    Widget way(IconData icon, String text, String link) => ActionChip(
          avatar: Icon(icon, size: 16, color: cs.primary),
          label: Text(text, textDirection: TextDirection.ltr, style: TextStyle(fontSize: 13, color: cs.primary)),
          shape: const StadiumBorder(),
          visualDensity: VisualDensity.compact,
          onPressed: () => openLink(context, link),
        );
    final body = Wrap(spacing: 8, runSpacing: 6, crossAxisAlignment: WrapCrossAlignment.center, children: [
      Row(mainAxisSize: MainAxisSize.min, children: [
        Icon(Icons.campaign_outlined, size: 20, color: Brand.of(context).deal),
        const SizedBox(width: 6),
        Flexible(
          child: Text(slim ? 'عايز إعلانك هنا؟ كلّمنا' : 'مكان إعلانك هنا: عندك متجر أو براند؟ كلّمنا ونتفق',
              style: const TextStyle(fontSize: 13.5, fontWeight: FontWeight.w600)),
        ),
      ]),
      way(Icons.mail_outline, email, 'mailto:$email'),
      way(Icons.chat_outlined, phone, 'https://wa.me/${phone.substring(1)}'),
    ]);
    if (slim) return Padding(padding: const EdgeInsets.only(top: 8), child: body);
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(borderRadius: BorderRadius.circular(14), border: Border.all(color: cs.outline)),
      child: body,
    );
  }
}
