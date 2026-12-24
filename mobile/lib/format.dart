// Numbers, prices and times written the way the site writes them in Arabic.
const _arDigits = ['٠', '١', '٢', '٣', '٤', '٥', '٦', '٧', '٨', '٩'];

String arNum(num n) {
  final whole = n.round();
  final s = whole.abs().toString();
  final b = StringBuffer();
  for (var i = 0; i < s.length; i++) {
    if (i > 0 && (s.length - i) % 3 == 0) b.write('٬');
    b.write(_arDigits[int.parse(s[i])]);
  }
  return (whole < 0 ? '-' : '') + b.toString();
}

String currency = 'ج.م';

/// 44.95 -> (44, 95); 1299 -> (1299, 0); 89.7 -> (89, 70).
(int, int) priceParts(num n) {
  final cents = (n.abs() * 100).round();
  return (cents ~/ 100, cents % 100);
}

/// A price as plain text. Piasters are never written "٤٤٫٩٥" or "89,7" (read as 4495 / 897, mahdy 2026-12-24):
/// "١٬٢٩٩ ج.م", and with piasters in words "٤٤ جنيه و٩٥ قرش". On a card's own price use PriceText (widgets/price.dart):
/// the pounds large and the two-digit fraction small and raised, the way Amazon writes it.
String money(num? n) {
  if (n == null) return '';
  final (whole, frac) = priceParts(n);
  if (frac == 0) return '${arNum(whole)} $currency';
  return '${arNum(whole)} جنيه و${arNum(frac)} قرش';
}

/// The fraction's two digits in Arabic ("٠٥", "٩٥").
String fracDigits(int frac) => frac.toString().padLeft(2, '0').split('').map((d) => _arDigits[int.parse(d)]).join();

String pct(num n) => '${arNum(n)}٪';

double? asNum(dynamic v) => v is num ? v.toDouble() : (v is String ? double.tryParse(v) : null);

/// [at] in seconds since 1970, like the server's checked_at / created_at.
String ago(num? at) {
  if (at == null) return '';
  final m = ((DateTime.now().millisecondsSinceEpoch / 1000 - at) / 60).round();
  if (m < 1) return 'دلوقتي';
  if (m < 60) return 'من ${arNum(m)} دقيقة';
  final h = (m / 60).round();
  if (h < 24) return 'من ${arNum(h)} ساعة';
  final d = (h / 24).round();
  return d == 1 ? 'امبارح' : 'من ${arNum(d)} أيام';
}

/// A number with the Arabic noun it counts, in the form that number takes: 1 "عرض واحد", 2 "عرضين",
/// 3-10 the plural ("٣ عروض"), 11 and up the singular ("١٥ عرض"). ("3 عرض" read wrong, outside review 2026-12-15)
const _counted = {
  'عرض': ['عرض واحد', 'عرضين', 'عروض'],
  'منتج': ['منتج واحد', 'منتجين', 'منتجات'],
  'متجر': ['متجر واحد', 'متجرين', 'متاجر'],
  'مناسب': ['واحد مناسب', 'اتنين مناسبين', 'مناسبين'],
};

String countAr(num n, String noun) {
  final f = _counted[noun]!;
  final i = n.toInt();
  if (i == 1) return f[0];
  if (i == 2) return f[1];
  if (i == 0 || (i >= 3 && i <= 10)) return '${arNum(i)} ${f[2]}';
  return '${arNum(i)} $noun';
}
