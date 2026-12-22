// Paid spots ("إعلان") above the deals and a store's page, the same ones the site shows (GET /api/sponsored): each
// marked "إعلان", in its own box, no price, and never changing the order of anything else.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import 'common.dart';

class SponsoredBox extends StatefulWidget {
  const SponsoredBox(this.place, {super.key});
  final String place;

  @override
  State<SponsoredBox> createState() => _SponsoredBoxState();
}

class _SponsoredBoxState extends State<SponsoredBox> {
  List<Map<String, dynamic>> _items = const [];

  @override
  void initState() {
    super.initState();
    Api.instance.sponsored(widget.place).then((d) {
      final items = (d['items'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
      if (mounted) setState(() => _items = items);
    }).catchError((_) {}); // no spots when it fails: never an error on the page for an ad
  }

  @override
  Widget build(BuildContext context) {
    if (_items.isEmpty) return const SizedBox.shrink();
    final cs = Theme.of(context).colorScheme;
    return Padding(
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 0),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text('إعلانات مدفوعة، مش من ترتيبنا ولا أسعارنا المتأكدة', style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
        const SizedBox(height: 6),
        for (final i in _items)
          Card(
            elevation: 0,
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14), side: BorderSide(color: cs.outline)),
            child: ListTile(
              leading: ClipRRect(
                  borderRadius: BorderRadius.circular(8),
                  child: Container(color: Colors.white, child: StoreImage(i['image']?.toString(), size: 48))),
              title: Text(i['title']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w600)),
              subtitle: Text('إعلان · ${i['store'] ?? ''}${(i['note'] ?? '').toString().isEmpty ? '' : '\n${i['note']}'}'),
              isThreeLine: (i['note'] ?? '').toString().isNotEmpty,
              onTap: () => openLink(context, goUrl(i['url'].toString(), q: 'sponsored')),
            ),
          ),
      ]),
    );
  }
}
