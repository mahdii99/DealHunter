// Promo codes from legitimate sources (GET /api/coupons): copy the code, then open the store.
import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/common.dart';
import '../widgets/sponsored.dart';

class CouponsScreen extends StatefulWidget {
  const CouponsScreen({super.key, this.embedded = false});

  /// Inside the deals tab ("أكواد الخصم" next to the deals): the list alone, no header of its own.
  final bool embedded;

  @override
  State<CouponsScreen> createState() => _CouponsScreenState();
}

class _CouponsScreenState extends State<CouponsScreen> {
  List<Map<String, dynamic>>? _list;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final l = await Api.instance.coupons();
      setState(() => _list = l.whereType<Map>().map((m) => m.cast<String, dynamic>()).toList());
    } on ApiError catch (e) {
      setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final list = _list;
    final cs = Theme.of(context).colorScheme;
    final body = list == null
          ? LoadState(error: _error, onRetry: _load)
          : RefreshIndicator(
              onRefresh: _load,
              child: list.isEmpty
                  ? ListView(children: const [SizedBox(height: 120), LoadState(empty: 'مفيش كوبونات شغالة دلوقتي.')])
                  : ListView.separated(
                      padding: const EdgeInsets.all(12),
                      itemCount: list.length + 2, // + the paid spots' boxes, top and bottom
                      separatorBuilder: (_, _) => const SizedBox(height: 8),
                      itemBuilder: (_, n) {
                        if (n == 0) return const SponsoredBox('coupons', padding: EdgeInsets.zero);
                        if (n == list.length + 1) {
                          return const SponsoredBox('coupons', spot: 'bottom', padding: EdgeInsets.zero);
                        }
                        final c = list[n - 1];
                        final code = c['code']?.toString() ?? '';
                        final link = c['link']?.toString() ?? '';
                        final ends = asNum(c['expires_at']);
                        return Card(
                          elevation: 0,
                          margin: EdgeInsets.zero,
                          shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(16), side: BorderSide(color: cs.outlineVariant)),
                          child: Padding(
                            padding: const EdgeInsets.all(14),
                            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                              Text(c['store']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w800)),
                              if ((c['title'] ?? '').toString().isNotEmpty)
                                Padding(
                                  padding: const EdgeInsets.only(top: 4),
                                  child: Text(c['title'].toString(), style: TextStyle(color: cs.onSurfaceVariant)),
                                ),
                              if (ends != null)
                                Text('لحد ${_date(ends)}', style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
                              const SizedBox(height: 10),
                              Row(children: [
                                if (code.isNotEmpty)
                                  Expanded(
                                    child: OutlinedButton.icon(
                                      onPressed: () {
                                        Clipboard.setData(ClipboardData(text: code));
                                        toast(context, 'اتنسخ الكود $code');
                                      },
                                      icon: const Icon(Icons.copy_rounded, size: 18),
                                      label: Text(code, textDirection: TextDirection.ltr),
                                    ),
                                  ),
                                if (code.isNotEmpty && link.startsWith('http')) const SizedBox(width: 8),
                                if (link.startsWith('http'))
                                  FilledButton(
                                    onPressed: () {
                                      if (code.isNotEmpty) Clipboard.setData(ClipboardData(text: code));
                                      openLink(context, link);
                                    },
                                    child: const Text('افتح المتجر'),
                                  ),
                              ]),
                            ]),
                          ),
                        );
                      },
                    ),
            );
    if (widget.embedded) return body;
    return Scaffold(
      appBar: AppBar(
        title: const Text('أكواد الخصم', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: const [ThemeButton()],
      ),
      body: body,
    );
  }

  String _date(num at) {
    final d = DateTime.fromMillisecondsSinceEpoch((at * 1000).round());
    return '${arNum(d.day)}/${arNum(d.month)}';
  }
}
