// One checked offer, with the same labels the site's result card shows (static/index.html card()).
import 'package:material_ui/material_ui.dart';
import 'package:share_plus/share_plus.dart';

import '../api.dart';
import '../theme.dart';
import '../format.dart';
import '../revisit.dart';
import '../saved.dart';
import '../session.dart';
import 'common.dart';
import 'price.dart';
import 'price_chart.dart';

const _cond = {'used': 'مستعمل', 'refurbished': 'مجدد', 'open box': 'أوبن بوكس', 'maybe used': 'اتأكد إنه جديد'};

String? historyLine(Map<String, dynamic> p) {
  final price = asNum(p['price']) ?? 0;
  final v = p['price_verdict'];
  if (v is Map) {
    final days = arNum(asNum(v['days']) ?? 30);
    if (v['kind'] == 'real') return '✓ خصم حقيقي: أرخص سعر ليه في آخر $days يوم';
    if (v['kind'] == 'fake') return '⚠ الخصم مش حقيقي: ده سعره العادي آخر $days يوم';
    if (v['kind'] == 'higher') return 'كان أرخص: ${money(asNum(v['low']))} في آخر $days يوم';
  }
  final prev = asNum(p['previous_price']), low = asNum(p['lowest_seen']);
  if (prev != null && prev > price) return 'نزل من ${money(prev)} آخر مرة شفناه';
  if (low != null && low < price - 1) return 'أقل سعر شفناه في المتجر ده: ${money(low)}';
  if (prev != null && prev < price) return 'كان ${money(prev)} آخر مرة شفناه';
  return null;
}

class OfferCard extends StatelessWidget {
  const OfferCard({super.key, required this.offer, required this.index, required this.rank, this.query = ''});
  final Map<String, dynamic> offer;
  final int index; // place in the agent's list (0 = cheapest)
  final int rank; // place as shown
  final String query;

  @override
  Widget build(BuildContext context) {
    final p = offer;
    final cs = Theme.of(context).colorScheme;
    final price = asNum(p['price']);
    final old = asNum(p['old_price']);
    final disc = asNum(p['discount_pct']);
    final coupon = asNum(p['coupon_price']);
    final alt = p['alternative'] == true;
    final url = p['url']?.toString() ?? '';
    final hist = historyLine(p);
    final since = Revisit.line(p);
    final score = asNum(p['trust_score']) ?? 0;
    final badges = <Widget>[
      Badge2(p['store']?.toString() ?? ''),
      if (alt) Badge2(p['other_version'] == true ? 'نوع تاني' : 'بديل', kind: BadgeKind.warn),
      if (index == 0 && !alt) const Badge2('الأرخص', kind: BadgeKind.ok),
      if (p['above_budget'] != null) const Badge2('أغلى شوية من ميزانيتك', kind: BadgeKind.warn),
      if (disc != null && disc > 0 && !(old != null && price != null && old > price))
        Badge2('خصم ${pct(disc)}', kind: BadgeKind.deal),
      if ((p['branch'] ?? '').toString().isNotEmpty) Badge2('📍 ${p['branch']}', kind: BadgeKind.ok),
      if (p['best_deal'] == true) const Badge2('أحسن عرض', kind: BadgeKind.deal),
      if ((p['variant'] ?? '').toString().isNotEmpty) Badge2(p['variant'].toString()),
      if (p['condition'] != null) Badge2(_cond[p['condition']] ?? p['condition'].toString(), kind: BadgeKind.warn),
      if (p['seller_ad'] == true)
        const Badge2('إعلان من بائع', kind: BadgeKind.warn)
      else if (p['trusted'] == true)
        const Badge2('متجر مشهور', kind: BadgeKind.ok)
      else if (score >= 60)
        Badge2('متجر موثوق ${pct(score)}', kind: BadgeKind.ok)
      else if (score >= 40)
        Badge2('ثقة متوسطة ${pct(score)}')
      else
        const Badge2('متجر غير مؤكد', kind: BadgeKind.warn),
      if (p['seller_ad'] != true && p['verified'] == true)
        const Badge2('متوفر، اتأكدنا', kind: BadgeKind.ok)
      else if (p['seller_ad'] != true && p['verified'] == false)
        const Badge2('اتأكد إنه متوفر', kind: BadgeKind.warn),
      if ((p['option'] ?? '').toString().isNotEmpty)
        p['option_ok'] == true
            ? Badge2('${p['option']} متاح', kind: BadgeKind.ok)
            : Badge2('اتأكد من ${p['option']}', kind: BadgeKind.warn),
      if (p['unconfirmed'] == true) const Badge2('اتأكد من الموديل', kind: BadgeKind.warn),
    ];
    final best = rank == 0 && !alt;
    return Card(
      elevation: 0,
      margin: const EdgeInsets.only(bottom: 10),
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(16),
        side: BorderSide(color: best ? cs.primary : cs.outlineVariant, width: best ? 1.6 : 1),
      ),
      clipBehavior: Clip.antiAlias,
      child: InkWell(
        onTap: url.startsWith('http') ? () => openLink(context, goUrl(url, rank: rank, q: query)) : null,
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
            Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
              ClipRRect(
                  borderRadius: BorderRadius.circular(12),
                  child: Container(color: Colors.white, child: StoreImage(p['image']?.toString(), size: 92))),
              const SizedBox(width: 12),
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(p['title']?.toString() ?? '',
                      maxLines: 3,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontWeight: FontWeight.w600, height: 1.35)),
                  if ((p['note'] ?? '').toString().isNotEmpty)
                    Padding(
                      padding: const EdgeInsets.only(top: 4),
                      child: Text(p['note'].toString(), style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
                    ),
                  const SizedBox(height: 6),
                  Wrap(crossAxisAlignment: WrapCrossAlignment.end, spacing: 8, children: [
                    PriceText(price,
                        style: TextStyle(fontSize: 19, fontWeight: FontWeight.w800, color: cs.primary)),
                    if (old != null && price != null && old > price)
                      Text(money(old),
                          style: TextStyle(
                              decoration: TextDecoration.lineThrough, color: cs.onSurfaceVariant, fontSize: 13)),
                  ]),
                  if (old != null && price != null && old > price)
                    Text('وفّر ${money(old - price)}${disc != null && disc > 0 ? '، خصم ${pct(disc)}' : ''}',
                        style: TextStyle(fontSize: 12.5, color: Brand.of(context).deal, fontWeight: FontWeight.w600)),
                  if (p['checked_at'] != null)
                    Text('✓ اتشيّك ${ago(asNum(p['checked_at']))}',
                        style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
                  if (since != null)
                    Text(since,
                        style: TextStyle(
                            fontSize: 12,
                            color: since.startsWith('نزل') ? Brand.of(context).deal : cs.onSurfaceVariant,
                            fontWeight: since.startsWith('نزل') ? FontWeight.w600 : null)),
                  if (hist != null) Text(hist, style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
                  if (asNum(p['other_sellers_from']) != null)
                    Text('بياعين تانيين على نفس الصفحة من ${money(asNum(p['other_sellers_from']))}',
                        style: TextStyle(fontSize: 12, color: cs.tertiary)),
                  if (coupon != null && price != null)
                    Text('${money(coupon)} بعد كوبون ${money(price - coupon)} عند الدفع',
                        style: TextStyle(fontSize: 12, color: cs.tertiary)),
                ]),
              ),
            ]),
            const SizedBox(height: 10),
            Wrap(spacing: 6, runSpacing: 6, children: badges),
            const SizedBox(height: 10),
            Row(children: [
              Expanded(
                child: FilledButton.icon(
                  onPressed: url.startsWith('http') ? () => openLink(context, goUrl(url, rank: rank, q: query)) : null,
                  icon: const Icon(Icons.open_in_new_rounded, size: 18),
                  label: const Text('اشتري من المتجر'),
                ),
              ),
              const SizedBox(width: 8),
              FollowButton(offer: p),
            ]),
            if (url.startsWith('http')) OfferActions(offer: p, request: query),
          ]),
        ),
      ),
    );
  }
}

class FollowButton extends StatefulWidget {
  const FollowButton({super.key, required this.offer});
  final Map<String, dynamic> offer;

  @override
  State<FollowButton> createState() => _FollowButtonState();
}

class _FollowButtonState extends State<FollowButton> {
  bool _busy = false;

  @override
  Widget build(BuildContext context) {
    final s = Session.instance;
    return ListenableBuilder(
      listenable: s,
      builder: (context, _) {
        final on = s.watched.containsKey(widget.offer['url']?.toString());
        return OutlinedButton.icon(
          onPressed: _busy || !(widget.offer['url']?.toString().startsWith('https://') ?? false)
              ? null
              : () async {
                  if (!s.signedIn) {
                    toast(context, 'سجّل دخولك من «حسابي» عشان نبلغك لما سعره ينزل.');
                    return;
                  }
                  setState(() => _busy = true);
                  final err = await s.toggleFollow(widget.offer);
                  if (!mounted) return;
                  setState(() => _busy = false);
                  if (!context.mounted) return;
                  toast(context, err ?? (on ? 'وقفنا متابعة سعره.' : 'هنبلغك أول ما سعره ينزل.'));
                },
          icon: Icon(on ? Icons.notifications_active : Icons.notifications_none_rounded, size: 18),
          label: Text(on ? 'بتتابعه' : 'تابع السعر'),
        );
      },
    );
  }
}

const _reasons = {
  'wrong_product': 'منتج تاني مش اللي طلبته',
  'wrong_price': 'السعر غلط',
  'bad_store': 'المتجر مش موثوق',
  'sold_out': 'خلصان',
  'other': 'حاجة تانية',
};

/// Under every result, like the site's card: its price history, save it, share it, or say it's wrong.
class OfferActions extends StatelessWidget {
  const OfferActions({super.key, required this.offer, this.request = ''});
  final Map<String, dynamic> offer;
  final String request;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final style = TextButton.styleFrom(
      foregroundColor: cs.onSurfaceVariant,
      minimumSize: const Size(48, 44),
      padding: const EdgeInsets.symmetric(horizontal: 8),
      textStyle: const TextStyle(fontSize: 12.5, fontWeight: FontWeight.w600),
    );
    return Padding(
      padding: const EdgeInsets.only(top: 4),
      child: ValueListenableBuilder<List<Map<String, dynamic>>>(
        valueListenable: Saved.instance,
        builder: (context, _, _) {
          final saved = Saved.instance.has(offer['url']?.toString());
          return Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
            TextButton.icon(
              style: style,
              onPressed: () => showPriceHistory(context, offer),
              icon: const Icon(Icons.show_chart_rounded, size: 18),
              label: const Text('تاريخ السعر'),
            ),
            TextButton.icon(
              style: style,
              onPressed: () async {
                final on = await Saved.instance.toggle(offer);
                if (context.mounted) toast(context, on ? 'اتحفظ، هتلاقيه في «حسابي».' : 'شيلناه من المحفوظات.');
              },
              icon: Icon(saved ? Icons.bookmark_rounded : Icons.bookmark_border_rounded, size: 18),
              label: Text(saved ? 'محفوظ' : 'احفظ'),
            ),
            IconButton(
              tooltip: 'شارك',
              color: cs.onSurfaceVariant,
              onPressed: () => SharePlus.instance.share(ShareParams(
                  text: '${offer['title']} - ${money(asNum(offer['price']))} (${offer['store']})\n${offer['url']}')),
              icon: const Icon(Icons.share_outlined, size: 20),
            ),
            IconButton(
              tooltip: 'النتيجة دي غلط',
              color: cs.onSurfaceVariant,
              onPressed: () => _report(context),
              icon: const Icon(Icons.flag_outlined, size: 20),
            ),
          ]);
        },
      ),
    );
  }

  Future<void> _report(BuildContext context) async {
    final why = await showModalBottomSheet<String>(
      context: context,
      builder: (c) => SafeArea(
        child: Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(20, 0, 20, 8),
            child: Text('إيه الغلط في النتيجة دي؟', style: Theme.of(c).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700)),
          ),
          for (final e in _reasons.entries)
            ListTile(title: Text(e.value), onTap: () => Navigator.pop(c, e.key)),
          const SizedBox(height: 8),
        ]),
      ),
    );
    if (why == null) return;
    try {
      await Api.instance.report(why, offer, request);
      if (context.mounted) toast(context, 'شكرًا، هنراجعها ونصلحها.');
    } on ApiError catch (e) {
      if (context.mounted) toast(context, e.friendly);
    }
  }
}
