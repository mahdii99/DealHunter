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
