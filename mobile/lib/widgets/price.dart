// A card's price the way Amazon writes it: the pounds large and the two-digit piasters small and raised ("٤٤⁹⁵ ج.م"),
// so "٤٤٫٩٥" is never read as 4495 (mahdy, 2026-12-24). The same look as the site (app/money.py, fmtH in index.html).
import 'package:material_ui/material_ui.dart';

import '../format.dart';

class PriceText extends StatelessWidget {
  const PriceText(this.value, {super.key, required this.style});

  final num? value;
  final TextStyle style;

  @override
  Widget build(BuildContext context) {
    final n = value;
    if (n == null) return const SizedBox.shrink();
    final (whole, frac) = priceParts(n);
    if (frac == 0) return Text(money(n), style: style);
    final size = style.fontSize ?? DefaultTextStyle.of(context).style.fontSize ?? 14;
    // left to right on purpose: the currency on the left and the fraction right after the pounds, as an Arabic
    // price reads on screen ("ج.م ٤٤⁹⁵"); the whole price is one phrase for screen readers
    return Semantics(
      label: money(n),
      excludeSemantics: true,
      child: Row(
        mainAxisSize: MainAxisSize.min,
        textDirection: TextDirection.ltr,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text('$currency ', style: style),
          Text(arNum(whole), style: style),
          Padding(
            padding: EdgeInsets.only(top: size * 0.12, left: 1),
            child: Text(fracDigits(frac), style: style.copyWith(fontSize: size * 0.6, height: 1)),
          ),
        ],
      ),
    );
  }
}
