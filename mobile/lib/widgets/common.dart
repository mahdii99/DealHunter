import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api.dart';

/// A store picture through our server's copy, then the store's own picture, then a placeholder: never an empty box.
class StoreImage extends StatefulWidget {
  const StoreImage(this.url, {super.key, this.size = 96, this.direct = false});
  final String? url;
  final double size;

  /// The shop's own address first (already card-sized, e.g. Shopify's ?width=), then our copy: for the brands tab,
  /// whose pictures come from fast shop CDNs, so one small server isn't between the shopper and 60 pictures.
  final bool direct;

  @override
  State<StoreImage> createState() => _StoreImageState();
}

class _StoreImageState extends State<StoreImage> {
  int _try = 0;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final placeholder = Container(
      width: widget.size,
      height: widget.size,
      color: cs.surfaceContainerHighest,
      child: Icon(Icons.shopping_bag_outlined, color: cs.onSurfaceVariant),
    );
    final u = widget.url ?? '';
    if (!u.startsWith('http') || _try > 1) return placeholder;
    final src = (_try == 0) != widget.direct ? imgUrl(u) : u;
    return Image.network(
      src,
      key: ValueKey(src),
      width: widget.size,
      height: widget.size,
      // decoded at the size shown: a shop's 5000 px photo decoded whole was slow and could leave the card blank
      cacheWidth: (widget.size * MediaQuery.devicePixelRatioOf(context)).round(),
      fit: BoxFit.contain,
      errorBuilder: (_, _, _) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted) setState(() => _try++);
        });
        return placeholder;
      },
    );
  }
}

class Badge2 extends StatelessWidget {
  const Badge2(this.text, {super.key, this.kind = BadgeKind.plain});
  final String text;
  final BadgeKind kind;

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    final (Color bg, Color fg) = switch (kind) {
      BadgeKind.ok => dark ? (const Color(0xFF103A35), const Color(0xFF5EEAD4)) : (const Color(0xFFDDF1EC), const Color(0xFF0B5F58)),
      BadgeKind.warn => dark ? (const Color(0xFF3A2E10), const Color(0xFFFCD34D)) : (const Color(0xFFFDF1DC), const Color(0xFF9A4D00)),
      BadgeKind.deal => dark ? (const Color(0xFF3A2112), const Color(0xFFFDBA74)) : (const Color(0xFFFDEBE1), const Color(0xFFB93A0A)),
      BadgeKind.plain => (Theme.of(context).colorScheme.surfaceContainerHighest, Theme.of(context).colorScheme.onSurfaceVariant),
    };
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(20)),
      child: Text(text, style: TextStyle(fontSize: 11.5, color: fg, fontWeight: FontWeight.w600)),
    );
  }
}

enum BadgeKind { plain, ok, warn, deal }

Future<void> openLink(BuildContext context, String url) async {
  final ok = await launchUrl(Uri.parse(url), mode: LaunchMode.externalApplication);
  if (!ok && context.mounted) toast(context, 'مقدرناش نفتح الرابط.');
}

void toast(BuildContext context, String text) {
  ScaffoldMessenger.of(context)
    ..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(text), behavior: SnackBarBehavior.floating));
}

/// Shown while a list loads, when it fails (with a retry) or when it's empty.
class LoadState extends StatelessWidget {
  const LoadState({super.key, this.error, this.empty, this.onRetry});
  final String? error;
  final String? empty;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    if (error == null && empty == null) return const Center(child: CircularProgressIndicator());
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          Icon(error != null ? Icons.wifi_off_rounded : Icons.inbox_outlined,
              size: 40, color: Theme.of(context).colorScheme.outline),
          const SizedBox(height: 12),
          Text(error ?? empty!, textAlign: TextAlign.center),
          if (onRetry != null) ...[
            const SizedBox(height: 12),
            OutlinedButton(onPressed: onRetry, child: const Text('جرّب تاني')),
          ],
        ]),
      ),
    );
  }
}
