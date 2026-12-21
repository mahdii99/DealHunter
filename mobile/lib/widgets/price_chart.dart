// A store page's price over time, like the site's chart (app/pricechart.py): a step line of the prices we read, the
// lowest marked, the newest price at the end. Drawn on the phone from the points, so it follows light and dark mode.
import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';

/// [points]: {"price", "seen_at"} oldest first (seen_at in seconds). [now] adds today's checked price at the end.
class PriceChart extends StatelessWidget {
  const PriceChart({super.key, required this.points, this.now, this.height = 120});
  final List<Map<String, dynamic>> points;
  final num? now;
  final double height;

  List<(double, double)> get _series {
    final out = <(double, double)>[
      for (final p in points)
        if (asNum(p['price']) != null && asNum(p['seen_at']) != null) (asNum(p['seen_at'])!, asNum(p['price'])!)
    ];
    final t = DateTime.now().millisecondsSinceEpoch / 1000;
    if (now != null && (out.isEmpty || (out.last.$2 - now!).abs() >= 1)) out.add((t, now!.toDouble()));
    if (out.isNotEmpty && out.last.$1 < t - 3600) out.add((t, out.last.$2)); // the line runs to today
    return out;
  }

  @override
  Widget build(BuildContext context) {
    final s = _series;
    final cs = Theme.of(context).colorScheme;
    final prices = s.map((p) => p.$2).toSet();
    if (s.length < 2 || points.isEmpty) {
      return Text('لسه بنجمع تاريخ سعره: أول ما نشوفه كذا مرة هيظهر هنا.',
          style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant));
    }
    final low = s.map((p) => p.$2).reduce(math.min), high = s.map((p) => p.$2).reduce(math.max);
    final days = ((s.last.$1 - s.first.$1) / 86400).round();
    return Semantics(
      label: 'تاريخ السعر: أقل سعر ${money(low)}، أعلى سعر ${money(high)}، آخر ${arNum(days)} يوم',
      child: ExcludeSemantics(
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          SizedBox(
            height: height,
            child: CustomPaint(
              painter: _ChartPainter(s, line: cs.primary, fill: cs.primary.withValues(alpha: .10), grid: cs.outlineVariant,
                  low: Brand.of(context).ok, flat: prices.length == 1),
            ),
          ),
          const SizedBox(height: 6),
          Row(children: [
            Expanded(
                child: Text('أقل سعر: ${money(low)}',
                    style: TextStyle(fontSize: 12, fontWeight: FontWeight.w600, color: Brand.of(context).ok))),
            Text('أعلى سعر: ${money(high)}', style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
          ]),
          Text('آخر ${arNum(math.max(days, 1))} يوم، ${arNum(points.length)} قراية من صفحة المتجر',
              style: TextStyle(fontSize: 11.5, color: cs.onSurfaceVariant)),
        ]),
      ),
    );
  }
}

class _ChartPainter extends CustomPainter {
  _ChartPainter(this.s, {required this.line, required this.fill, required this.grid, required this.low, required this.flat});
  final List<(double, double)> s;
  final Color line, fill, grid, low;
  final bool flat;

  @override
  void paint(Canvas canvas, Size size) {
    final t0 = s.first.$1, t1 = s.last.$1;
    var lo = s.map((p) => p.$2).reduce(math.min), hi = s.map((p) => p.$2).reduce(math.max);
    if (hi - lo < 1) {
      lo -= 1;
      hi += 1;
    }
    final pad = (hi - lo) * .15;
    lo -= pad;
    hi += pad;
    // RTL screen, but time runs left to right like every price chart (the site's too)
    double x(double t) => t1 == t0 ? 0 : (t - t0) / (t1 - t0) * size.width;
    double y(double v) => size.height - (v - lo) / (hi - lo) * size.height;
    final g = Paint()
      ..color = grid
      ..strokeWidth = 1;
    for (var i = 0; i <= 2; i++) {
      final yy = size.height * i / 2;
      canvas.drawLine(Offset(0, yy), Offset(size.width, yy), g);
    }
    final path = Path()..moveTo(x(s.first.$1), y(s.first.$2));
    for (var i = 1; i < s.length; i++) {
      path
        ..lineTo(x(s[i].$1), y(s[i - 1].$2)) // a price holds until the next reading: steps, not slopes
        ..lineTo(x(s[i].$1), y(s[i].$2));
    }
    final area = Path.from(path)
      ..lineTo(size.width, size.height)
      ..lineTo(0, size.height)
      ..close();
    canvas.drawPath(area, Paint()..color = fill);
    canvas.drawPath(
        path,
        Paint()
          ..color = line
          ..style = PaintingStyle.stroke
          ..strokeWidth = 2.4
          ..strokeJoin = StrokeJoin.round);
    final minP = s.reduce((a, b) => b.$2 < a.$2 ? b : a);
    if (!flat) canvas.drawCircle(Offset(x(minP.$1), y(minP.$2)), 4.5, Paint()..color = low);
    canvas.drawCircle(Offset(x(s.last.$1), y(s.last.$2)), 4.5, Paint()..color = line);
  }

  @override
  bool shouldRepaint(_ChartPainter old) => old.s != s || old.line != line;
}

/// The sheet under a result's "تاريخ السعر": the store page's saved prices (GET /api/history) and the honest label.
Future<void> showPriceHistory(BuildContext context, Map<String, dynamic> offer) => showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      builder: (c) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 0, 20, 24),
          child: FutureBuilder<Map<String, dynamic>>(
            future: Api.instance.history(offer['url'].toString(),
                price: asNum(offer['price']), old: asNum(offer['old_price'])),
            builder: (c, snap) {
              final cs = Theme.of(c).colorScheme;
              final head = Text('سعره في ${offer['store'] ?? 'المتجر'} آخر ٩٠ يوم',
                  style: Theme.of(c).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700));
              if (snap.hasError) {
                return Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.stretch, children: [
                  head,
                  const SizedBox(height: 12),
                  Text(snap.error is ApiError ? (snap.error as ApiError).friendly : 'حصلت مشكلة، جرّب تاني.'),
                ]);
              }
              if (!snap.hasData) {
                return const SizedBox(height: 160, child: Center(child: CircularProgressIndicator()));
              }
              final h = snap.data!;
              final pts = (h['points'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
              final v = h['verdict'];
              return Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.stretch, children: [
                head,
                Text(offer['title']?.toString() ?? '',
                    maxLines: 2, overflow: TextOverflow.ellipsis, style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant)),
                const SizedBox(height: 16),
                PriceChart(points: pts, now: asNum(offer['price']), height: 150),
                if (v is Map && (v['text'] ?? '').toString().isNotEmpty) ...[
                  const SizedBox(height: 12),
                  VerdictLine(v.cast<String, dynamic>()),
                ],
              ]);
            },
          ),
        ),
      ),
    );

/// "خصم حقيقي" / "الخصم مش حقيقي" from the price history (pricechart.verdict), with an icon, not colour alone.
class VerdictLine extends StatelessWidget {
  const VerdictLine(this.v, {super.key});
  final Map<String, dynamic> v;

  @override
  Widget build(BuildContext context) {
    final real = v['kind'] == 'real';
    final fake = v['kind'] == 'fake';
    final color = real ? Brand.of(context).ok : (fake ? Brand.of(context).deal : Theme.of(context).colorScheme.onSurfaceVariant);
    return Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Icon(real ? Icons.verified_outlined : (fake ? Icons.info_outline_rounded : Icons.timeline_rounded), size: 17, color: color),
      const SizedBox(width: 6),
      Expanded(child: Text(v['text'].toString(), style: TextStyle(fontSize: 12.5, color: color, fontWeight: FontWeight.w600))),
    ]);
  }
}
