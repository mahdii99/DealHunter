// The sections a shopper follows deals of (the site's interests tiles, app/interests.py): asked once after
// signing in, and from the account menu any time. Deals we measured in those sections are sent as notifications.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../session.dart';
import '../theme.dart';
import '../widgets/common.dart';

const interestIcons = <String, IconData>{
  'phones': Icons.smartphone_rounded,
  'computers': Icons.laptop_rounded,
  'electronics': Icons.tv_rounded,
  'appliances': Icons.local_laundry_service_outlined,
  'kitchen': Icons.soup_kitchen_outlined,
  'accessories': Icons.headphones_rounded,
  'fashion': Icons.checkroom_rounded,
  'shoes': Icons.snowshoeing_rounded,
  'perfumes': Icons.spa_outlined,
  'beauty': Icons.face_retouching_natural_rounded,
  'kids': Icons.toys_outlined,
  'gaming': Icons.sports_esports_outlined,
  'sports': Icons.fitness_center_rounded,
  'grocery': Icons.local_grocery_store_outlined,
  'auto': Icons.directions_car_outlined,
};

const frequencyNames = <String, String>{
  'instant': 'أول ما نلاقي',
  'daily': 'مرة في اليوم',
  'weekly': 'مرة في الأسبوع',
  'off': 'متبعتش',
};

/// "تابع القسم ده" / "تابع القسمين دول" / "تابع 3 أقسام"
String followLabel(int n) => n == 0
    ? 'احفظ'
    : n == 1
        ? 'تابع القسم ده'
        : n == 2
            ? 'تابع القسمين دول'
            : 'تابع ${arNum(n)} ${n <= 10 ? 'أقسام' : 'قسم'}';

/// "عرض واحد" / "عرضين" / "3 عروض" / "12 عرض" today
String dealsToday(int n) => '${n == 1 ? 'عرض واحد' : n == 2 ? 'عرضين' : '${arNum(n)} ${n <= 10 ? 'عروض' : 'عرض'}'} النهارده';

class InterestsScreen extends StatefulWidget {
  const InterestsScreen({super.key, this.first = false});

  /// true: shown right after signing in (a "later" button, the off choice hidden)
  final bool first;

  @override
  State<InterestsScreen> createState() => _InterestsScreenState();
}

class _InterestsScreenState extends State<InterestsScreen> {
  List<Map<String, dynamic>>? _groups;
  String? _error;
  late Set<String> _picked;
  late String _often;
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    final prefs = (Session.instance.user?['prefs'] as Map?) ?? const {};
    _picked = {for (final k in (prefs['interests'] as List? ?? const [])) k.toString()};
    final f = prefs['deal_alerts']?.toString() ?? 'daily';
    _often = widget.first && f == 'off' ? 'daily' : f;
    _load();
  }

  Future<void> _load() async {
    try {
      final d = await Api.instance.get('/api/interests');
      if (mounted) {
        setState(() => _groups = (d['groups'] as List? ?? const []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList());
      }
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  Future<void> _save({bool skip = false}) async {
    setState(() => _busy = true);
    final prefs = <String, dynamic>{
      'interests_asked': true,
      if (!skip) 'interests': [for (final g in _groups ?? const <Map<String, dynamic>>[]) if (_picked.contains(g['key'])) g['key']],
      if (!skip) 'deal_alerts': _often,
    };
    try {
      await Session.instance.savePrefs(prefs);
      if (!mounted) return;
      if (!skip) toast(context, _picked.isEmpty ? 'اتحفظ.' : 'تمام! هنبعتلك أحسن العروض في الأقسام دي.');
      Navigator.of(context).pop();
    } on ApiError catch (e) {
      if (mounted) toast(context, e.friendly);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final groups = _groups;
    return PopScope(
      canPop: !widget.first,
      onPopInvokedWithResult: (popped, _) {
        if (!popped && !_busy) _save(skip: true); // back on the first ask = "later" (asked once only)
      },
      child: Scaffold(
        appBar: AppBar(
          title: const Text('اهتماماتي', style: TextStyle(fontWeight: FontWeight.w800)),
          automaticallyImplyLeading: !widget.first,
        ),
        body: groups == null
            ? LoadState(error: _error, onRetry: () {
                setState(() => _error = null);
                _load();
              })
            : ListView(padding: const EdgeInsets.fromLTRB(16, 4, 16, 16), children: [
                Text('إيه اللي يهمك تشتريه؟',
                    style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800)),
                const SizedBox(height: 4),
                Text('اختار الأقسام اللي بتحبها، وأول ما نلاقي فيها خصم حقيقي هنبعتلك إشعار.',
                    style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
                const SizedBox(height: 14),
                GridView.count(
                  crossAxisCount: 3,
                  shrinkWrap: true,
                  physics: const NeverScrollableScrollPhysics(),
                  mainAxisSpacing: 8,
                  crossAxisSpacing: 8,
                  childAspectRatio: 0.86,
                  children: [for (final g in groups) _tile(g)],
                ),
                const SizedBox(height: 16),
                const Text('نبعتلك كل قد إيه؟', style: TextStyle(fontWeight: FontWeight.w700)),
                const SizedBox(height: 8),
                Wrap(spacing: 8, runSpacing: 8, children: [
                  for (final f in frequencyNames.keys)
                    if (!widget.first || f != 'off')
                      ChoiceChip(
                        label: Text(frequencyNames[f]!),
                        selected: _often == f,
                        onSelected: (_) => setState(() => _often = f),
                      ),
                ]),
                const SizedBox(height: 12),
                Text('بنبعت بس الخصومات اللي اتأكدنا منها بنفسنا من تاريخ السعر، مش أي «خصم» المتجر بيكتبه. '
                    'تقدر تغيّر اختياراتك من حسابي في أي وقت.',
                    style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12, height: 1.6)),
              ]),
        bottomNavigationBar: groups == null
            ? null
            : SafeArea(
                child: Padding(
                  padding: const EdgeInsets.fromLTRB(16, 8, 16, 12),
                  child: Row(children: [
                    if (widget.first) ...[
                      OutlinedButton(
                        onPressed: _busy ? null : () => _save(skip: true),
                        style: OutlinedButton.styleFrom(minimumSize: const Size(88, 50)),
                        child: const Text('بعدين'),
                      ),
                      const SizedBox(width: 8),
                    ],
                    Expanded(
                      child: FilledButton(
                        onPressed: _busy || (widget.first && _picked.isEmpty) ? null : () => _save(),
                        style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
                        child: Text(followLabel(_picked.length)),
                      ),
                    ),
                  ]),
                ),
              ),
      ),
    );
  }

  Widget _tile(Map<String, dynamic> g) {
    final cs = Theme.of(context).colorScheme;
    final brand = Brand.of(context);
    final key = g['key'].toString();
    final on = _picked.contains(key);
    final n = (g['deals'] as num?)?.toInt() ?? 0;
    return Material(
      color: on ? brand.soft : cs.surfaceContainerLowest,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(14),
        side: BorderSide(color: on ? cs.primary : cs.outlineVariant, width: on ? 1.6 : 1),
      ),
      child: InkWell(
        borderRadius: BorderRadius.circular(14),
        onTap: () => setState(() => on ? _picked.remove(key) : _picked.add(key)),
        child: Stack(children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(6, 12, 6, 8),
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              CircleAvatar(
                radius: 22,
                backgroundColor: on ? cs.primary : brand.soft,
                child: Icon(interestIcons[key] ?? Icons.local_offer_outlined, color: on ? cs.onPrimary : brand.ink),
              ),
              const SizedBox(height: 6),
              Text(g['ar']?.toString() ?? key,
                  textAlign: TextAlign.center,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontWeight: FontWeight.w700, fontSize: 13, height: 1.25, color: on ? brand.ink : null)),
              if (n > 0)
                Text(dealsToday(n), style: TextStyle(fontSize: 11, color: cs.onSurfaceVariant)),
            ]),
          ),
          if (on)
            PositionedDirectional(
              top: 6,
              end: 6,
              child: CircleAvatar(radius: 10, backgroundColor: cs.primary, child: Icon(Icons.check, size: 13, color: cs.onPrimary)),
            ),
        ]),
      ),
    );
  }
}
