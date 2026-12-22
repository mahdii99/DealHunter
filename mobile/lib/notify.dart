// Price-drop notifications on the phone itself, with sound, like other shopping apps: also while the app is closed.
// Android checks the account's alerts in the background about every 15 minutes (WorkManager, the shortest it allows;
// the server's own price checks run a few times a day, so nothing is missed). Each alert is shown once: the newest
// alert id shown is kept on the phone.
// Instant: with Firebase Cloud Messaging the server sends each alert the moment it's made, and Android shows it with
// sound even with the app closed (like Jumia's). The background check stays as a safety net; the alert's id travels
// with the push, so the same alert never rings twice.
import 'dart:io' show Platform;
import 'dart:ui' show DartPluginRegistrant;

import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:workmanager/workmanager.dart';

import 'api.dart';

class PhoneAlerts {
  PhoneAlerts._();

  static final _plugin = FlutterLocalNotificationsPlugin();
  static bool _ready = false;
  static const _shownKey = 'alerts_shown_up_to';
  static const _task = 'catchna-alerts';
  static const _channel = AndroidNotificationChannel(
    'price_drops',
    'نزول الأسعار',
    description: 'لما سعر منتج بتتابعه ينزل',
    importance: Importance.high,
  );

  /// A notification was tapped: the app opens its alerts list.
  static final ValueNotifier<bool> openAlerts = ValueNotifier(false);

  static bool get _phone => !kIsWeb && (Platform.isAndroid || Platform.isIOS);

  static Future<void> init() async {
    if (_ready || !_phone) return;
    await _plugin.initialize(
      settings: const InitializationSettings(
        android: AndroidInitializationSettings('ic_stat_notify'),
        iOS: DarwinInitializationSettings(
            requestAlertPermission: false, requestBadgePermission: false, requestSoundPermission: false),
      ),
      onDidReceiveNotificationResponse: (_) => openAlerts.value = true,
    );
    await _plugin
        .resolvePlatformSpecificImplementation<AndroidFlutterLocalNotificationsPlugin>()
        ?.createNotificationChannel(_channel);
    _ready = true;
  }

  /// Opened from a notification while the app was closed.
  static Future<void> checkLaunch() async {
    if (!_phone) return;
    await init();
    final d = await _plugin.getNotificationAppLaunchDetails();
    if (d?.didNotificationLaunchApp ?? false) openAlerts.value = true;
  }

  /// Asks for the right to show notifications (Android 13+, iPhone): once the shopper signs in or follows a price.
  static Future<void> ask() async {
    if (!_phone) return;
    await init();
    await _plugin.resolvePlatformSpecificImplementation<AndroidFlutterLocalNotificationsPlugin>()?.requestNotificationsPermission();
    await _plugin
        .resolvePlatformSpecificImplementation<IOSFlutterLocalNotificationsPlugin>()
        ?.requestPermissions(alert: true, badge: true, sound: true);
  }

  static String? _pushToken;
  static bool _pushListening = false;

  /// Firebase, Android only for now (iPhone push needs the Apple developer account). Null when it can't start.
  static Future<FirebaseMessaging?> _messaging() async {
    if (kIsWeb || !Platform.isAndroid) return null;
    try {
      if (Firebase.apps.isEmpty) await Firebase.initializeApp();
      return FirebaseMessaging.instance;
    } catch (_) {
      return null;
    }
  }

  /// Signed in: this phone's token goes to the server, so alerts arrive the moment they're made.
  static Future<void> startPush() async {
    final m = await _messaging();
    if (m == null) return;
    if (!_pushListening) {
      _pushListening = true;
      FirebaseMessaging.onBackgroundMessage(pushInBackground);
      // with the app open Android doesn't show it by itself: shown here, with the same sound and channel
      FirebaseMessaging.onMessage.listen((msg) => showPush(msg.data, msg.notification?.title, msg.notification?.body));
      FirebaseMessaging.onMessageOpenedApp.listen((_) => openAlerts.value = true);
      // the FCM token, which the server's HTTP v1 send takes; the newer installation-id register() is off by default
      // on Android and turns the token API off
      // ignore: deprecated_member_use
      m.onTokenRefresh.listen((t) {
        _pushToken = t;
        Api.instance.pushToken(t, 'android').catchError((_) {});
      });
      if (await m.getInitialMessage() != null) openAlerts.value = true;
    }
    // ignore: deprecated_member_use
    final t = await m.getToken();
    if (t == null) return;
    _pushToken = t;
    await Api.instance.pushToken(t, 'android');
  }

  /// Signing out: this phone stops getting the account's alerts.
  static Future<void> stopPush() async {
    // ignore: deprecated_member_use
    final t = _pushToken ?? await (await _messaging())?.getToken();
    if (t == null) return;
    _pushToken = null;
    await Api.instance.dropPushToken(t);
  }

  /// A push that came while the app was open: shown once, remembered so the background check skips it.
  static Future<void> showPush(Map<String, dynamic> data, String? title, String? body) async {
    final id = int.tryParse('${data['id'] ?? ''}') ?? 0;
    final prefs = await SharedPreferences.getInstance();
    if (id > 0 && id <= (prefs.getInt(_shownKey) ?? 0)) return;
    await markShownId(id);
    await init();
    await _plugin.show(
      id: id,
      title: title,
      body: body,
      notificationDetails: _details(body ?? ''),
      payload: data['url']?.toString(),
    );
  }

  static Future<void> markShownId(int id) async {
    if (id <= 0) return;
    final prefs = await SharedPreferences.getInstance();
    if (id > (prefs.getInt(_shownKey) ?? 0)) await prefs.setInt(_shownKey, id);
  }

  static NotificationDetails _details(String body) => NotificationDetails(
        android: AndroidNotificationDetails(_channel.id, _channel.name,
            channelDescription: _channel.description,
            importance: Importance.high,
            priority: Priority.high,
            styleInformation: BigTextStyleInformation(body)),
        iOS: const DarwinNotificationDetails(presentSound: true, presentBadge: true, presentAlert: true),
      );

  /// Android: the background check, kept across app restarts and reboots.
  static Future<void> startBackground() async {
    if (kIsWeb || !Platform.isAndroid) return;
    startPush().catchError((_) {});
    await Workmanager().initialize(alertsInBackground);
    await Workmanager().registerPeriodicTask(_task, _task,
        frequency: const Duration(minutes: 15),
        constraints: Constraints(networkType: NetworkType.connected),
        existingWorkPolicy: ExistingPeriodicWorkPolicy.keep);
  }

  static Future<void> stopBackground() async {
    if (kIsWeb || !Platform.isAndroid) return;
    await stopPush().catchError((_) {});
    await Workmanager().cancelByUniqueName(_task);
  }

  /// Shows the unseen alerts not shown before; the first time (a new phone or sign-in) only remembers where they
  /// are, so old alerts don't ring all at once. Returns how many were shown.
  static Future<int> showNew(List<dynamic> alerts) async {
    final list = alerts.whereType<Map>().toList();
    final ids = list.map((n) => (n['id'] as num?)?.toInt() ?? 0);
    final top = ids.isEmpty ? 0 : ids.reduce((a, b) => a > b ? a : b);
    final prefs = await SharedPreferences.getInstance();
    final before = prefs.getInt(_shownKey);
    if (top > (before ?? 0)) await prefs.setInt(_shownKey, top);
    if (before == null || !_phone) return 0;
    final fresh = list.where((n) => ((n['id'] as num?)?.toInt() ?? 0) > before && n['seen'] != true).toList().reversed;
    await init();
    var shown = 0;
    for (final n in fresh.take(5)) {
      await _plugin.show(
        id: (n['id'] as num).toInt(),
        title: n['title']?.toString(),
        body: n['body']?.toString(),
        notificationDetails: _details(n['body']?.toString() ?? ''),
        payload: n['url']?.toString(),
      );
      shown++;
    }
    return shown;
  }

  /// The alerts the shopper has seen in the app: never shown as a notification later.
  static Future<void> markShown(List<dynamic> alerts) async {
    final ids = alerts.whereType<Map>().map((n) => (n['id'] as num?)?.toInt() ?? 0);
    if (ids.isEmpty) return;
    final top = ids.reduce((a, b) => a > b ? a : b);
    final prefs = await SharedPreferences.getInstance();
    if (top > (prefs.getInt(_shownKey) ?? 0)) await prefs.setInt(_shownKey, top);
  }

  /// One check: the account's alerts, new ones shown. Used in the background and while the app is open.
  static Future<void> check() async {
    await Api.instance.load();
    if (!Api.instance.hasSession) return;
    final d = await Api.instance.notifications();
    await showNew(d['notifications'] as List? ?? const []);
  }
}

/// Firebase's entry for a push that came with the app closed: Android has shown it already; its id is remembered so
/// the background check doesn't show it again.
@pragma('vm:entry-point')
Future<void> pushInBackground(RemoteMessage msg) async {
  await PhoneAlerts.markShownId(int.tryParse(msg.data['id']?.toString() ?? '') ?? 0);
}

/// WorkManager's entry: runs in its own isolate with the app closed.
@pragma('vm:entry-point')
void alertsInBackground() {
  Workmanager().executeTask((task, _) async {
    DartPluginRegistrant.ensureInitialized();
    try {
      await PhoneAlerts.check();
    } catch (_) {}  // (no network, signed out): the next run tries again
    return true;
  });
}
