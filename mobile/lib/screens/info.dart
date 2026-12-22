// The site's other pages in the app: the complaints & suggestions box (the site's feedback sheet and /contact, POST
// /api/feedback), "عن Catchna" (/about) and the products the shopper saved.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../saved.dart';
import '../theme.dart';
import '../widgets/common.dart';

class FeedbackScreen extends StatefulWidget {
  const FeedbackScreen({super.key});

  @override
  State<FeedbackScreen> createState() => _FeedbackScreenState();
}

class _FeedbackScreenState extends State<FeedbackScreen> {
  final _msg = TextEditingController();
  final _contact = TextEditingController();
  String _kind = 'suggestion';
  bool _busy = false, _done = false;
  String? _error;

  @override
  void dispose() {
    _msg.dispose();
    _contact.dispose();
    super.dispose();
  }

  Future<void> _send() async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await Api.instance.feedback(_kind, _msg.text.trim(), _contact.text.trim());
      if (mounted) setState(() => _done = true);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.status == 429 ? e.friendly : 'مقدرناش نبعت الرسالة، جرّب تاني.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(title: const Text('الشكاوى والمقترحات'), actions: const [ThemeButton()]),
      body: _done
          ? LoadStateDone(onOk: () => Navigator.pop(context))
          : ListView(padding: const EdgeInsets.fromLTRB(16, 16, 16, 32), children: [
              Text('رأيك بيفرق معانا، وبنرد على كل رسالة فيها وسيلة تواصل.',
                  style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
              const SizedBox(height: 18),
              Text('نوع الرسالة', style: Theme.of(context).textTheme.titleSmall?.copyWith(fontWeight: FontWeight.w700)),
              const SizedBox(height: 8),
              Wrap(spacing: 8, runSpacing: 8, children: [
                for (final k in const {'complaint': 'شكوى', 'suggestion': 'اقتراح', 'result': 'مشكلة في نتيجة', 'question': 'سؤال'}.entries)
                  ChoiceChip(label: Text(k.value), selected: _kind == k.key, onSelected: (_) => setState(() => _kind = k.key)),
              ]),
              const SizedBox(height: 18),
              TextField(
                controller: _msg,
                minLines: 5,
                maxLines: 10,
                maxLength: 2000,
                onChanged: (_) => setState(() {}),
                decoration: const InputDecoration(
                  labelText: 'رسالتك',
                  alignLabelWithHint: true,
                  hintText: 'احكيلنا حصل إيه، أو نفسك الأبلكيشن يعمل إيه...',
                ),
              ),
              const SizedBox(height: 8),
              TextField(
                controller: _contact,
                maxLength: 200,
                keyboardType: TextInputType.emailAddress,
                textDirection: TextDirection.ltr,
                decoration: const InputDecoration(
                  labelText: 'إيميلك أو رقمك',
                  helperText: 'اختياري، عشان نرد عليك',
                  counterText: '',
                ),
              ),
              if (_error != null) ...[
                const SizedBox(height: 12),
                Text(_error!, style: TextStyle(color: cs.error)),
              ],
              const SizedBox(height: 20),
              FilledButton.icon(
                onPressed: _busy || _msg.text.trim().length < 3 ? null : _send,
                icon: _busy
                    ? const SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2))
                    : const Icon(Icons.send_rounded),
                label: const Text('ابعت الرسالة'),
                style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
              ),
            ]),
    );
  }
}

class LoadStateDone extends StatelessWidget {
  const LoadStateDone({super.key, required this.onOk});
  final VoidCallback onOk;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          Icon(Icons.mark_email_read_outlined, size: 56, color: Brand.of(context).ok),
          const SizedBox(height: 14),
          Text('وصلتنا رسالتك، شكرًا!', style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800)),
          const SizedBox(height: 6),
          Text('هنراجعها في أقرب وقت، ولو سبت وسيلة تواصل هنرد عليك.',
              textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant)),
          const SizedBox(height: 18),
          FilledButton(onPressed: onOk, child: const Text('تمام')),
        ]),
      ),
    );
  }
}

/// The site's /about page, in the app.
class AboutScreen extends StatelessWidget {
  const AboutScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final h = Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800);
    Widget p(String t) => Padding(padding: const EdgeInsets.only(bottom: 10), child: Text(t, style: const TextStyle(height: 1.7)));
    Widget point(IconData icon, String title, String t) => Padding(
          padding: const EdgeInsets.only(bottom: 12),
          child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Container(
              width: 36,
              height: 36,
              decoration: BoxDecoration(color: Brand.of(context).soft, borderRadius: BorderRadius.circular(10)),
              child: Icon(icon, size: 19, color: Brand.of(context).ink),
            ),
            const SizedBox(width: 12),
            Expanded(
              child: Text.rich(TextSpan(children: [
                TextSpan(text: '$title: ', style: const TextStyle(fontWeight: FontWeight.w700)),
                TextSpan(text: t),
              ]), style: const TextStyle(height: 1.6)),
            ),
          ]),
        );
    return Scaffold(
      appBar: AppBar(title: const Text('عن Catchna'), actions: const [ThemeButton()]),
      body: ListView(padding: const EdgeInsets.fromLTRB(18, 16, 18, 32), children: [
        Text('Catchna (كاتشنا)', style: Theme.of(context).textTheme.headlineSmall?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 6),
        p('اسمه جاي من Catch + نا: «إحنا اللي بنصطادلك أرخص سعر». Catchna مجاني وبيساعدك تعرف تشتري منين وبكام: '
            'بتكتب اللي عايزه بكلامك العادي، وبنفهم طلبك وندوّر في المتاجر الأونلاين ونجيبلك العروض اللي تناسبك.'),
        const SizedBox(height: 6),
        Text('بنشتغل إزاي', style: h),
        const SizedBox(height: 10),
        point(Icons.verified_outlined, 'سعر متشيّك بس',
            'مبنعرضش سعر إلا لما نكون فتحنا صفحة المنتج في المتجر نفسه واتأكدنا منه، وجنب كل سعر مكتوب اتشيّك إمتى.'),
        point(Icons.straighten_rounded, 'المقاس والتوفر', 'لو طلبت مقاس أو سعة معينة بنتأكد إنها موجودة ومتاحة قبل ما نعرضها.'),
        point(Icons.storefront_outlined, 'متاجر كتير', 'أمازون مصر ونون وجوميا وبي تك ومتاجر تانية معروفة.'),
        point(Icons.show_chart_rounded, 'تاريخ السعر', 'بنتابع الأسعار كل يوم، عشان تعرف الخصم حقيقي ولا السعر كان كده من الأول.'),
        const SizedBox(height: 6),
        Text('مستقلين عن المتاجر', style: h),
        const SizedBox(height: 8),
        p('Catchna مش تبع أي متجر ومبيبعش حاجة، والشراء بيتم في موقع المتجر نفسه. بعض لينكات المتاجر لينكات شراكة: لو اشتريت '
            'ممكن ناخد عمولة صغيرة من المتجر، ودا مش بيغيّر السعر عليك ولا ترتيب النتايج. ده اللي بيخلّي Catchna مجاني.'),
        Text('مين ورا Catchna', style: h),
        const SizedBox(height: 8),
        p('مشروع مستقل بيطوّره محمد مهدي (Mohamed Mahdi) من مصر.'),
        const SizedBox(height: 6),
        OutlinedButton.icon(
          onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => const FeedbackScreen())),
          icon: const Icon(Icons.chat_bubble_outline_rounded),
          label: const Text('ابعتلنا سؤال أو اقتراح'),
        ),
        const SizedBox(height: 8),
        Wrap(alignment: WrapAlignment.center, children: [
          TextButton(onPressed: () => openLink(context, '$apiBase/privacy'), child: const Text('سياسة الخصوصية')),
          TextButton(onPressed: () => openLink(context, '$apiBase/terms'), child: const Text('شروط الاستخدام')),
          TextButton(onPressed: () => openLink(context, '$apiBase/for-stores'), child: const Text('عندك متجر؟')),
        ]),
        Text('catchna.com', textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant)),
      ]),
    );
  }
}

/// The products the shopper saved from the results.
class SavedList extends StatelessWidget {
  const SavedList({super.key, this.shrink = false});
  final bool shrink;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return ValueListenableBuilder<List<Map<String, dynamic>>>(
      valueListenable: Saved.instance,
      builder: (context, list, _) {
        if (list.isEmpty) {
          return shrink
              ? Text('دوس «احفظ» تحت أي نتيجة وهتلاقيها هنا.', style: TextStyle(color: cs.onSurfaceVariant))
              : const LoadState(empty: 'دوس «احفظ» تحت أي نتيجة وهتلاقيها هنا.');
        }
        return ListView.separated(
          shrinkWrap: shrink,
          physics: shrink ? const NeverScrollableScrollPhysics() : null,
          padding: shrink ? EdgeInsets.zero : const EdgeInsets.all(12),
          itemCount: list.length,
          separatorBuilder: (_, _) => const SizedBox(height: 8),
          itemBuilder: (c, i) {
            final s = list[i];
            final url = s['url']?.toString() ?? '';
            return Card(
              child: ListTile(
                contentPadding: const EdgeInsetsDirectional.fromSTEB(10, 6, 0, 6),
                leading: ClipRRect(
                  borderRadius: BorderRadius.circular(8),
                  child: Container(color: Colors.white, child: StoreImage(s['image']?.toString(), size: 52)),
                ),
                title: Text(s['title']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
                subtitle: Text('${money(asNum(s['price']))}، ${s['store']}'),
                onTap: url.startsWith('http') ? () => openLink(c, goUrl(url, q: 'saved')) : null,
                trailing: IconButton(
                  tooltip: 'شيله من المحفوظات',
                  icon: const Icon(Icons.bookmark_remove_outlined),
                  onPressed: () => Saved.instance.toggle(s),
                ),
              ),
            );
          },
        );
      },
    );
  }
}
