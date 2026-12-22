// The bell at the top of every main screen, like other shopping apps: the unseen price alerts on it, and the alerts
// list one tap away.
import 'package:material_ui/material_ui.dart';

import '../format.dart';
import '../screens/account.dart';
import '../session.dart';
import '../theme.dart';

/// A tab to switch to (main.dart listens): the account tab from the alerts screen when signed out.
final ValueNotifier<int?> goToTab = ValueNotifier<int?>(null);
const accountTab = 4;

class AlertsBell extends StatelessWidget {
  const AlertsBell({super.key});

  @override
  Widget build(BuildContext context) {
    final s = Session.instance;
    return ListenableBuilder(
      listenable: s,
      builder: (context, _) => IconButton(
        tooltip: s.unseen > 0 ? 'التنبيهات، ${arNum(s.unseen)} جديدة' : 'التنبيهات',
        onPressed: () => openAlerts(context),
        icon: Badge(
          isLabelVisible: s.unseen > 0,
          label: Text(arNum(s.unseen)),
          backgroundColor: Brand.of(context).deal,
          child: Icon(s.unseen > 0 ? Icons.notifications_active_rounded : Icons.notifications_none_rounded),
        ),
      ),
    );
  }
}

void openAlerts(BuildContext context) =>
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => const AlertsScreen()));

class AlertsScreen extends StatelessWidget {
  const AlertsScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final s = Session.instance;
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(title: const Text('التنبيهات'), actions: const [ThemeButton()]),
      body: ListenableBuilder(
        listenable: s,
        builder: (context, _) => s.signedIn
            ? const AlertsList()
            : Center(
                child: Padding(
                  padding: const EdgeInsets.all(32),
                  child: Column(mainAxisSize: MainAxisSize.min, children: [
                    Icon(Icons.notifications_active_outlined, size: 56, color: cs.primary),
                    const SizedBox(height: 14),
                    Text('سجّل دخولك ونبلغك أول ما السعر ينزل',
                        textAlign: TextAlign.center,
                        style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800)),
                    const SizedBox(height: 8),
                    Text('دوس «تابع السعر» تحت أي منتج، وهيوصلك إشعار على الموبايل بصوت حتى لو الأبلكيشن مقفول.',
                        textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
                    const SizedBox(height: 20),
                    FilledButton.icon(
                      onPressed: () {
                        Navigator.of(context).pop();
                        goToTab.value = accountTab;
                      },
                      icon: const Icon(Icons.login_rounded),
                      label: const Text('سجّل الدخول'),
                    ),
                  ]),
                ),
              ),
      ),
    );
  }
}
