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

String money(num? n) => n == null ? '' : '${arNum(n)} $currency';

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
