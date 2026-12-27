// The app's look: the same colours as the site (app/theme.py), light and dark, and the shopper's choice between them.
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Light unless the shopper picks dark or "like the phone" (mahdy 2026-12-19); saved, so the app opens the way the
/// shopper left it.
class ThemeChoice extends ValueNotifier<ThemeMode> {
  ThemeChoice._() : super(ThemeMode.light);
  static final instance = ThemeChoice._();
  static const _key = 'theme_mode';

  Future<void> load() async {
    final p = await SharedPreferences.getInstance();
    value = ThemeMode.values.firstWhere((m) => m.name == p.getString(_key), orElse: () => ThemeMode.light);
  }

  Future<void> set(ThemeMode m) async {
    value = m;
    (await SharedPreferences.getInstance()).setString(_key, m.name);
  }

  /// The header button: flips what the shopper sees now.
  void flip(BuildContext context) =>
      set(Theme.of(context).brightness == Brightness.dark ? ThemeMode.light : ThemeMode.dark);
}

/// Colours that Material's scheme has no slot for (deal orange, checked green), per mode.
@immutable
class Brand extends ThemeExtension<Brand> {
  const Brand(
      {required this.deal, required this.dealSoft, required this.ok, required this.soft, required this.ink, required this.info});
  final Color deal, dealSoft, ok, soft, ink;

  /// prices (the site's --new-text blue): the price-list section's colour
  final Color info;

  static Brand of(BuildContext context) => Theme.of(context).extension<Brand>()!;

  @override
  Brand copyWith({Color? deal, Color? dealSoft, Color? ok, Color? soft, Color? ink, Color? info}) => Brand(
      info: info ?? this.info,
      deal: deal ?? this.deal,
      dealSoft: dealSoft ?? this.dealSoft,
      ok: ok ?? this.ok,
      soft: soft ?? this.soft,
      ink: ink ?? this.ink);

  @override
  Brand lerp(Brand? other, double t) => other == null
      ? this
      : Brand(
          info: Color.lerp(info, other.info, t)!,
          deal: Color.lerp(deal, other.deal, t)!,
          dealSoft: Color.lerp(dealSoft, other.dealSoft, t)!,
          ok: Color.lerp(ok, other.ok, t)!,
          soft: Color.lerp(soft, other.soft, t)!,
          ink: Color.lerp(ink, other.ink, t)!);
}

const _font = 'IBMPlexSansArabic';

ThemeData appTheme(Brightness b) {
  final dark = b == Brightness.dark;
  final bg = dark ? const Color(0xFF0A1110) : const Color(0xFFF5F8F7);
  final card = dark ? const Color(0xFF121C1A) : Colors.white;
  final card2 = dark ? const Color(0xFF192623) : const Color(0xFFEEF3F1);
  final text = dark ? const Color(0xFFE8F0EE) : const Color(0xFF0F1F1C);
  final muted = dark ? const Color(0xFFA0B1AC) : const Color(0xFF51625D);
  final border = dark ? const Color(0xFF22322F) : const Color(0xFFE0E8E5);
  final border2 = dark ? const Color(0xFF30443F) : const Color(0xFFC9D6D2);
  final accent = dark ? const Color(0xFF2DD4BF) : const Color(0xFF0F766E);
  final onAccent = dark ? const Color(0xFF04221F) : Colors.white;
  final soft = dark ? const Color(0xFF0F3531) : const Color(0xFFE1F3EE);
  final ink = dark ? const Color(0xFF5EEAD4) : const Color(0xFF0B5F58);
  final deal = dark ? const Color(0xFFFDBA74) : const Color(0xFFC2410C);
  final dealSoft = dark ? const Color(0xFF3A2112) : const Color(0xFFFFF0E6);

  final scheme = ColorScheme(
    brightness: b,
    primary: accent,
    onPrimary: onAccent,
    primaryContainer: soft,
    onPrimaryContainer: ink,
    secondary: ink,
    onSecondary: onAccent,
    secondaryContainer: soft,
    onSecondaryContainer: ink,
    tertiary: deal,
    onTertiary: dark ? const Color(0xFF2A1205) : Colors.white,
    tertiaryContainer: dealSoft,
    onTertiaryContainer: deal,
    error: dark ? const Color(0xFFF87171) : const Color(0xFFDC2626),
    onError: dark ? const Color(0xFF2A0707) : Colors.white,
    surface: bg,
    onSurface: text,
    onSurfaceVariant: muted,
    surfaceContainerLowest: card,
    surfaceContainerLow: card,
    surfaceContainer: card,
    surfaceContainerHigh: card2,
    surfaceContainerHighest: card2,
    outline: border2,
    outlineVariant: border,
    inverseSurface: text,
    onInverseSurface: bg,
    inversePrimary: dark ? const Color(0xFF0F766E) : const Color(0xFF5EEAD4),
    shadow: Colors.black,
    scrim: Colors.black,
    surfaceTint: Colors.transparent,
  );
  final round12 = RoundedRectangleBorder(borderRadius: BorderRadius.circular(12));
  final base = ThemeData(colorScheme: scheme, fontFamily: _font, useMaterial3: true);
  return base.copyWith(
    scaffoldBackgroundColor: bg,
    cardColor: card,
    dividerColor: border,
    extensions: [Brand(deal: deal, dealSoft: dealSoft, ok: dark ? const Color(0xFF34D399) : const Color(0xFF047857), soft: soft, ink: ink,
          info: dark ? const Color(0xFF93C5FD) : const Color(0xFF1D4ED8))],
    textTheme: base.textTheme.apply(bodyColor: text, displayColor: text),
    appBarTheme: AppBarTheme(
      backgroundColor: bg,
      foregroundColor: text,
      centerTitle: false,
      elevation: 0,
      scrolledUnderElevation: 0,
      titleTextStyle: TextStyle(fontFamily: _font, fontSize: 20, fontWeight: FontWeight.w700, color: text),
      shape: Border(bottom: BorderSide(color: border)),
    ),
    cardTheme: CardThemeData(
      color: card,
      elevation: 0,
      margin: EdgeInsets.zero,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16), side: BorderSide(color: border)),
      clipBehavior: Clip.antiAlias,
    ),
    navigationBarTheme: NavigationBarThemeData(
      backgroundColor: card,
      surfaceTintColor: Colors.transparent,
      indicatorColor: soft,
      height: 66,
      elevation: 0,
      labelTextStyle: WidgetStateProperty.resolveWith((s) => TextStyle(
          fontFamily: _font,
          // 13.5 and semi-bold: at 12 "حسابي" was read as "حوالي" (mahdy 2026-12-22)
          fontSize: 13.5,
          height: 1.2,
          fontWeight: s.contains(WidgetState.selected) ? FontWeight.w700 : FontWeight.w600,
          color: s.contains(WidgetState.selected) ? ink : muted)),
      iconTheme: WidgetStateProperty.resolveWith((s) => IconThemeData(color: s.contains(WidgetState.selected) ? ink : muted)),
    ),
    chipTheme: ChipThemeData(
      backgroundColor: card,
      selectedColor: soft,
      side: BorderSide(color: border),
      shape: const StadiumBorder(),
      labelStyle: TextStyle(fontFamily: _font, color: text, fontSize: 13.5),
      secondaryLabelStyle: TextStyle(fontFamily: _font, color: ink, fontSize: 13.5, fontWeight: FontWeight.w600),
      checkmarkColor: ink,
      padding: const EdgeInsets.symmetric(horizontal: 6),
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: card,
      hintStyle: TextStyle(color: muted),
      contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
      border: OutlineInputBorder(borderRadius: BorderRadius.circular(14), borderSide: BorderSide(color: border)),
      enabledBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(14), borderSide: BorderSide(color: border)),
      focusedBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(14), borderSide: BorderSide(color: accent, width: 1.6)),
    ),
    filledButtonTheme: FilledButtonThemeData(
      style: FilledButton.styleFrom(
          shape: round12, minimumSize: const Size(48, 46), textStyle: const TextStyle(fontFamily: _font, fontWeight: FontWeight.w700)),
    ),
    outlinedButtonTheme: OutlinedButtonThemeData(
      style: OutlinedButton.styleFrom(
          shape: round12,
          minimumSize: const Size(48, 44),
          foregroundColor: ink,
          side: BorderSide(color: border2),
          textStyle: const TextStyle(fontFamily: _font, fontWeight: FontWeight.w600)),
    ),
    textButtonTheme: TextButtonThemeData(style: TextButton.styleFrom(foregroundColor: ink, shape: round12)),
    segmentedButtonTheme: SegmentedButtonThemeData(
      style: SegmentedButton.styleFrom(
          selectedBackgroundColor: soft, selectedForegroundColor: ink, side: BorderSide(color: border2)),
    ),
    bottomSheetTheme: BottomSheetThemeData(
      backgroundColor: card,
      surfaceTintColor: Colors.transparent,
      showDragHandle: true,
      shape: const RoundedRectangleBorder(borderRadius: BorderRadius.vertical(top: Radius.circular(22))),
    ),
    dialogTheme: DialogThemeData(
        backgroundColor: card, surfaceTintColor: Colors.transparent, shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20))),
    snackBarTheme: SnackBarThemeData(behavior: SnackBarBehavior.floating, shape: round12),
    popupMenuTheme: PopupMenuThemeData(
        color: card, surfaceTintColor: Colors.transparent, shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14))),
    progressIndicatorTheme: ProgressIndicatorThemeData(color: accent),
    listTileTheme: ListTileThemeData(iconColor: muted, shape: round12),
  );
}

/// Sun in dark mode, moon in light mode: the header switch on every tab.
class ThemeButton extends StatelessWidget {
  const ThemeButton({super.key});

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    return IconButton(
      tooltip: dark ? 'الوضع الفاتح' : 'الوضع الليلي',
      icon: Icon(dark ? Icons.light_mode_outlined : Icons.dark_mode_outlined),
      onPressed: () => ThemeChoice.instance.flip(context),
    );
  }
}

/// Light, dark or like the phone: the account menu's "المظهر".
Future<void> pickTheme(BuildContext context) => showModalBottomSheet<void>(
      context: context,
      builder: (c) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 0, 20, 24),
          child: ValueListenableBuilder<ThemeMode>(
            valueListenable: ThemeChoice.instance,
            builder: (c, mode, _) => Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.stretch, children: [
              Text('المظهر', style: Theme.of(c).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700)),
              const SizedBox(height: 14),
              SegmentedButton<ThemeMode>(
                showSelectedIcon: false,
                segments: const [
                  ButtonSegment(value: ThemeMode.light, icon: Icon(Icons.light_mode_outlined), label: Text('فاتح')),
                  ButtonSegment(value: ThemeMode.dark, icon: Icon(Icons.dark_mode_outlined), label: Text('غامق')),
                  ButtonSegment(value: ThemeMode.system, icon: Icon(Icons.phone_android_outlined), label: Text('زي الموبايل')),
                ],
                selected: {mode},
                onSelectionChanged: (s) => ThemeChoice.instance.set(s.first),
              ),
            ]),
          ),
        ),
      ),
    );
