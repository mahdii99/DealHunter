// One checked offer, with the same labels the site's result card shows (static/index.html card()).
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../theme.dart';
import '../format.dart';
import '../session.dart';
import 'common.dart';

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
      if (p['trusted'] == true)
        const Badge2('متجر مشهور', kind: BadgeKind.ok)
      else if (score >= 60)
        Badge2('متجر موثوق ${pct(score)}', kind: BadgeKind.ok)
      else if (score >= 40)
        Badge2('ثقة متوسطة ${pct(score)}')
      else
        const Badge2('متجر غير مؤكد', kind: BadgeKind.warn),
      if (p['verified'] == true)
        const Badge2('متوفر، اتأكدنا', kind: BadgeKind.ok)
      else if (p['verified'] == false)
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
                    Text(money(price),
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
              _FollowButton(offer: p),
            ]),
          ]),
        ),
      ),
    );
  }
}

class _FollowButton extends StatefulWidget {
  const _FollowButton({required this.offer});
  final Map<String, dynamic> offer;

  @override
  State<_FollowButton> createState() => _FollowButtonState();
}

class _FollowButtonState extends State<_FollowButton> {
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
