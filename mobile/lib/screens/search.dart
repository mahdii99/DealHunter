// The chat search, like the site's: the shopper writes what they want, the agent asks, recommends or searches, and
// the checked offers appear while the search goes on (POST /api/chat/stream).
import 'dart:async';
import 'dart:typed_data';

import 'package:image_picker/image_picker.dart';
import 'package:speech_to_text/speech_to_text.dart';

import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../revisit.dart';
import '../session.dart';
import '../theme.dart';
import 'brands.dart';
import 'deals.dart';
import 'prices.dart';
import '../widgets/alerts_bell.dart';
import '../widgets/common.dart';
import '../widgets/offer_card.dart';

const _builtInIdeas = ['لابتوب للمذاكرة تحت ٢٠ ألف', 'هدية لأمي في حدود ٥٠٠', 'مكنسة روبوت كويسة', 'سماعة بلوتوث للجيم'];
// answer fields only useful while it's on screen: not saved with the conversation (same list as the site)
const _slim = ['timings', 'llm_usage', 'store_errors', 'queries', 'requirements', 'sold_out_dropped', 'source', 'mode'];

/// One exchange: what the shopper said and the agent's answer (or its progress while it works).
class Turn {
  Turn(this.said);
  String said;
  Uint8List? photo; // a photo search: the picture the shopper sent (shown, never saved)
  String? saw; // what the photo shows, as the server read it
  String? look; // look-alike products from the local brands: /brands?look=<this>
  Map<String, dynamic>? d;
  Map<String, dynamic>? early; // first checked offers while the search goes on
  String status = 'بفهم طلبك...';
  String reply = '';
  String? error;
  bool running = true;
  bool moreBusy = false;
  String moreStatus = '';
  bool steering = false; // a message written while a search ran (ChatController.steer)
  String? steerNote; // ... that the running search took: what we said about it
}

class ChatController extends ChangeNotifier {
  ChatController._();
  static final ChatController instance = ChatController._();

  final List<Turn> turns = [];
  List<Map<String, String>> history = [];
  String currentRequest = '';
  String chatId = newId();
  Turn? running;
  StreamSubscription<StreamEvent>? _sub;
  String? _runId;  // the search running now, for /api/chat/stop when the shopper drops it
  final Stopwatch watch = Stopwatch();

  /// What the screen says while the connection is down: the search goes on and continues when it is back.
  static const reconnecting = 'النت فصل عندك، أول ما يرجع هكمل من مكاني...';

  void newChat() {
    _sub?.cancel();
    if (_runId != null) Api.instance.stopRun(_runId!);
    _runId = null;
    running = null;
    turns.clear();
    _queued = null;
    history = [];
    currentRequest = '';
    chatId = newId();
    notifyListeners();
  }

  /// A saved conversation (the site saves the same shape, so chats move between the site and the app).
  void open(String id, Map<String, dynamic> data) {
    newChat();
    chatId = id;
    history = [
      for (final m in (data['history'] as List? ?? []).whereType<Map>())
        {'role': m['role'].toString(), 'text': m['text'].toString()}
    ];
    currentRequest = data['currentRequest']?.toString() ?? '';
    for (final t in (data['turns'] as List? ?? []).whereType<Map>()) {
      final turn = Turn(t['u']?.toString() ?? '')
        ..d = (t['d'] as Map?)?.cast<String, dynamic>()
        ..running = false;
      turns.add(turn);
    }
    notifyListeners();
  }

  Map<String, dynamic>? _lastSearch() {
    for (final t in turns.reversed) {
      final d = t.d;
      if (d != null && (d['action'] ?? 'search') == 'search' && (d['results'] as List? ?? []).isNotEmpty) return d;
    }
    return null;
  }

  /// The results on screen now, so a question about them ("أنهي أحسن؟") gets a real answer.
  List<Map<String, dynamic>> _shownResults() {
    final d = _lastSearch();
    if (d == null) return [];
    return (d['results'] as List).whereType<Map>().take(12).map((p) {
      final v = p['price_verdict'];
      return <String, dynamic>{
        'title': p['title'] ?? '', 'price': p['price'], 'old_price': p['old_price'],
        'discount_pct': p['discount_pct'], 'store': p['store'] ?? '', 'trusted': p['trusted'] == true,
        'trust_score': p['trust_score'], 'verified': p['verified'], 'condition': p['condition'],
        'unconfirmed': p['unconfirmed'] == true, 'lowest_seen': p['lowest_seen'],
        'previous_price': p['previous_price'], 'note': p['note'],
        'real_discount': v is Map ? v['kind'] : null,
      };
    }).toList();
  }

  Map<String, dynamic> _lastBudget() {
    for (final t in turns.reversed) {
      final d = t.d;
      if (d != null && (d.containsKey('max_price') || d.containsKey('min_price'))) {
        return {'budget_min': d['min_price'], 'budget_max': d['max_price']};
      }
    }
    return {};
  }

  /// "أحسن موبايل": the top models side by side, as the site shows it: each column's price and store from its card
  /// (checked now), the rows from the answer's comparison; null with fewer than 2 of its models still listed.
  static Map? compareTable(Map d) {
    final c = d['compare'];
    if (c is! Map || c['urls'] is! List || c['rows'] is! List) return null;
    final res = (d['results'] as List? ?? []).whereType<Map>().toList();
    final names = (c['names'] as List? ?? []);
    final cols = <(int, Map)>[];
    final urls = c['urls'] as List;
    for (var i = 0; i < urls.length; i++) {
      final p = res.where((r) => r['url'] == urls[i]).firstOrNull;
      if (p != null) cols.add((i, p));
    }
    if (cols.length < 2) return null;
    return {
      'columns': ['', for (final x in cols) (x.$1 < names.length ? names[x.$1] : x.$2['title']).toString()],
      'rows': [
        ['السعر', for (final x in cols) '${money(x.$2['coupon_price'] ?? x.$2['price'])} (${x.$2['store']})'],
        for (final r in (c['rows'] as List).whereType<List>())
          [r.isEmpty ? '' : r[0].toString(), for (final x in cols) x.$1 + 1 < r.length ? r[x.$1 + 1].toString() : '؟'],
      ],
    };
  }

  static String said(Map<String, dynamic> d) {
    final action = d['action'] ?? 'search';
    if (action == 'ask') return d['question']?.toString() ?? '';
    if (action == 'answer') {
      final tb = d['table'];
      final rows = tb is Map && tb['rows'] is List
          ? ' ${(tb['rows'] as List).map((r) => (r as List).join(': ')).join('; ')}'
          : '';
      return '${d['answer'] ?? ''}$rows';
    }
    if (action == 'recommend') {
      return '${d['answer'] ?? ''} Suggested: ${(d['recommendations'] as List? ?? []).map((r) => r['name']).join('; ')}';
    }
    final res = (d['results'] as List? ?? []).take(5).toList();
    final top = [
      for (var i = 0; i < res.length; i++) '${i + 1}) ${res[i]['title']} - ${res[i]['price']} EGP (${res[i]['store']})'
    ].join('; ');
    final cmp = compareTable(d);
    final compared = cmp == null
        ? ''
        : 'Compared: ${(cmp['rows'] as List).map((r) => (r as List).join(' / ')).join('; ')} ${d['compare']['pick'] ?? ''}';
    return [d['understood'], d['summary'], if (top.isNotEmpty) 'Shown: $top', if (compared.isNotEmpty) compared, d['ask_after']]
        .where((x) => x != null && x.toString().isNotEmpty)
        .join(' ');
  }

  /// A search is running (its first answer may be on screen with more stores still coming).
  bool get searching => _runId != null;
  (Turn, String)? _queued; // written while a search ran, sent once it ends

  static const _steering = 'بضيف كلامك للطلب...';
  static const _queuedNote = 'هدوّر على ده أول ما البحث اللي شغال يخلص...';

  /// The shopper wrote while their search runs (the site's steer()): the server adds it to that search ("مقاس 44",
  /// "سامسونج بس"), answers it when it's a question (the search goes on), or it's another request: then the old
  /// search stops and this one starts.
  Future<void> steer(String text) async {
    text = text.trim();
    final runId = _runId;
    if (text.length < 2) return;
    if (runId == null) return send(text);
    final run = running ?? turns.lastWhere((t) => t.running, orElse: () => turns.last);
    final note = Turn(text)
      ..steering = true
      ..status = _steering;
    turns.add(note);
    notifyListeners();
    final ctx = history.length > 11 ? history.sublist(history.length - 11) : [...history];
    if (run.d == null && run.reply.isNotEmpty) ctx.add({'role': 'assistant', 'text': run.reply}); // e.g. its question
    Map<String, dynamic> r;
    try {
      r = await Api.instance.steer({
        'messages': [...ctx, {'role': 'user', 'text': text}],
        'request': currentRequest,
        'shown': _shownResults(),
        ..._lastBudget(),
        'run_id': runId,
      });
    } catch (_) {
      r = {'live': false};
    }
    if (r['applied'] == true && _runId == runId) {
      history.add({'role': 'user', 'text': text});
      note
        ..steerNote = (r['reply'] ?? 'ضفت "$text" لطلبك وبراجع النتايج عليه، والنتيجة هتتحدث هنا لوحدها.').toString()
        ..running = false;
      notifyListeners();
      return;
    }
    final answer = r['answer'];
    if (answer is Map) {  // a question about the offers, or one back to the shopper: answered, the search goes on
      final d = answer.cast<String, dynamic>();
      history
        ..add({'role': 'user', 'text': text})
        ..add({'role': 'assistant', 'text': _cut(said(d), 1500)});
      note
        ..d = d
        ..running = false;
      notifyListeners();
      return;
    }
    // another product: no use finishing the old one once it answered with the offers so far
    final interim = run.d != null;
    if (_runId == runId && (r['reason'] == 'new' || (interim && r['reason'] != 'ended'))) {
      _stopRun();
    } else if (_runId == runId) {
      note.status = _queuedNote;
      _queued = (note, text);
      notifyListeners();
      return;
    }
    note.steering = false;
    send(text, into: note);
  }

  /// Drops the running search (the shopper asked for something else).
  void _stopRun() {
    _sub?.cancel();
    if (_runId != null) Api.instance.stopRun(_runId!);
    _runId = null;
    final t = running ?? turns.where((x) => x.running && !x.steering).lastOrNull;
    if (t != null) {
      t.running = false;
      if (t.d != null) t.d = {...t.d!, 'pending': false};
      if (t.d == null && t.error == null) t.error = 'وقفت البحث ده عشان طلبك الجديد.';
    }
    running = null;
    watch.stop();
  }

  /// Search with a photo: the server says what product it shows, then the normal search runs on those words in the
  /// same bubble (the photo stays on it).
  Future<void> sendPhoto(Uint8List jpeg, String words) async {
    if (running != null) return;
    final turn = Turn(words.trim())
      ..photo = jpeg
      ..status = 'بشوف الصورة...';
    turns.add(turn);
    running = turn;
    watch
      ..reset()
      ..start();
    notifyListeners();
    void stop(String error) {
      turn.error = error;
      turn.running = false;
      running = null;
      watch.stop();
      notifyListeners();
    }

    try {
      final d = await Api.instance.photo(jpeg, words);
      turn.look = d['look']?.toString();
      final query = d['query']?.toString() ?? '';
      if (d['product'] != true || query.isEmpty) {
        stop(turn.look != null
            ? 'مش قادر أوصف الصورة دلوقتي، بس لقيتلك حاجات شبهها من البراندات المصرية.'
            : 'مش لاقي منتج واضح في الصورة. صوّر المنتج لوحده وقريب، أو ابعت سكرين شوت لصفحته، أو اكتب اسمه.');
        return;
      }
      turn.saw = d['label']?.toString() ?? query;
      running = null;
      send(query, into: turn);
    } on ApiError catch (e) {
      if (e.status == 0 || (e.status >= 500 && e.message.isEmpty)) {  // (a message = the server's own answer)
        Api.instance.reportError('image', e.status == 0 ? 'network' : 'http',
            status: e.status, step: 'بشوف الصورة...', request: words, error: e.toString());
      }
      stop(e.friendly);
    }
  }

  void send(String text, {Turn? into}) {
    text = text.trim();
    if (text.isEmpty || running != null) return;
    final turn = into ?? Turn(text);
    if (into == null) turns.add(turn);
    turn.status = 'بفهم طلبك...';
    running = turn;
    history.add({'role': 'user', 'text': text});
    watch
      ..reset()
      ..start();
    notifyListeners();
    final body = <String, dynamic>{
      'messages': history.length > 12 ? history.sublist(history.length - 12) : history,
      'request': currentRequest,
      'shown': _shownResults(),
      ..._lastBudget(),
      'run_id': newId(),
    };
    final runId = _runId = body['run_id'] as String;
    var answered = false;
    _sub = Api.instance.chatStream(body).listen((e) {
      switch (e.type) {
        case 'retry':
          turn.status = reconnecting;
        case 'status':
          turn.status = e.text ?? turn.status;
        case 'reply':
          turn.reply = e.text ?? '';
        case 'partial':
          turn.early = e.data;
        case 'done' || 'update':
          if (e.data != null) {
            _answer(turn, e.data!, answered);
            answered = true;
            if (e.data!['pending'] != true) turn.running = false;
          }
        case 'error':
          if (!answered) {
            turn.error = ApiError(e.status ?? 500, e.text ?? '').friendly;
            history.removeLast();
            _report('chat', e, turn.status, text);
          }
          turn.running = false;
      }
      notifyListeners();
    }, onDone: () {
      if (!answered && turn.error == null) {
        turn.error = ApiError(0).friendly;
        Api.instance.reportError('chat', 'no_answer', step: turn.status, request: text, error: 'stream ended');
      }
      turn.running = false;
      if (running == turn) running = null;
      if (_runId == runId) _runId = null;
      watch.stop();
      if (answered) _save();
      notifyListeners();
      final q = _queued;
      if (q != null && _runId == null && running == null) {
        _queued = null;
        q.$1.steering = false;
        send(q.$2, into: q.$1);
      }
    });
  }

  /// A stream error the app saw itself (not an error line from the server, which saved it already): to /admin.
  void _report(String where, StreamEvent e, String step, String request) {
    final kind = e.data?['local'];
    if (kind is! String) return;
    Api.instance.reportError(where, kind,
        status: e.status, step: step, request: request, error: (e.data?['error'] ?? '').toString());
  }

  void _answer(Turn turn, Map<String, dynamic> d, bool again) {
    // what the agent said it understood, as the shopper read it while it searched, stays on the answer
    // (not when its question waits under the offers: the line on top says what was found)
    if ((d['action'] ?? 'search') == 'search' && turn.reply.isNotEmpty && (d['ask_after'] ?? '').toString().isEmpty) {
      d = {...d, 'understood': turn.reply};
    }
    d = Revisit.instance.mark(d);
    turn.d = d;
    if ((d['action'] ?? 'search') == 'search' || (d['action'] == 'ask' && d['new_request'] == true)) {
      // (a question about a new request: the answer to it is read against that request)
      currentRequest = (d['request'] ?? currentRequest).toString();
    }
    final msg = {'role': 'assistant', 'text': _cut(said(d), 1500)};
    if (again && history.isNotEmpty && history.last['role'] == 'assistant') {
      history[history.length - 1] = msg;
    } else {
      history.add(msg);
    }
    // the shopper can read and type while the rest of the stores are searched
    if (d['pending'] == true && running == turn) running = null;
  }

  static String _cut(String s, int n) => s.length > n ? s.substring(0, n) : s;

  Future<void> more(Turn turn) async {
    final d = turn.d;
    if (d == null || turn.moreBusy) return;
    final req = (d['request'] ?? d['query'] ?? currentRequest).toString();
    if (req.length < 2) return;
    turn.moreBusy = true;
    turn.moreStatus = 'بدور في متاجر تانية...';
    notifyListeners();
    Map<String, dynamic>? got;
    String? err;
    await for (final e in Api.instance.moreStores(req)) {
      if (e.type == 'status') turn.moreStatus = e.text ?? turn.moreStatus;
      if (e.type == 'retry') turn.moreStatus = reconnecting;
      if (e.type == 'done') got = e.data;
      if (e.type == 'error') {
        err = ApiError(e.status ?? 500, e.text ?? '').friendly;
        _report('more', e, turn.moreStatus, req);
      }
      notifyListeners();
    }
    turn.moreBusy = false;
    final added = (got?['results'] as List? ?? []).isNotEmpty;
    if (got != null && !added) {
      turn.moreStatus = (got['summary'] ?? 'ملقيناش عروض تانية متأكدين من سعرها دلوقتي.').toString();
    } else if (got != null) {
      final results = List<dynamic>.from(d['results'] as List? ?? []);
      final have = results.map((p) => p['url']).toSet();
      results.addAll((got['results'] as List? ?? []).where((p) => !have.contains(p['url'])));
      turn.d = {
        ...d,
        'results': results,
        'count': results.length,
        'more_stores': false,
        if ((got['summary'] ?? '').toString().isNotEmpty)
          'summary': [d['summary'], got['summary']].where((x) => x != null && '$x'.isNotEmpty).join(' '),
      };
      _save();
    } else {
      turn.moreStatus = err ?? ApiError(0).friendly;
    }
    notifyListeners();
  }

  Future<void> _save() async {
    if (!Session.instance.signedIn || turns.isEmpty) return;
    final kept = turns.where((t) => t.d != null).toList();
    if (kept.isEmpty) return;
    final last = kept.length > 8 ? kept.sublist(kept.length - 8) : kept;
    final data = {
      'history': history.length > 16 ? history.sublist(history.length - 16) : history,
      'currentRequest': currentRequest,
      'turns': [
        for (final t in last)
          {
            'u': t.said.isNotEmpty ? t.said : (t.saw ?? ''),
            'd': {
              for (final e in t.d!.entries)
                if (!_slim.contains(e.key)) e.key: e.value,
              'pending': false
            }
          }
      ],
    };
    try {
      await Api.instance.saveChat(chatId, _cut(kept.first.said, 200), data);
    } catch (_) {}
  }
}

class SearchScreen extends StatefulWidget {
  const SearchScreen({super.key});

  @override
  State<SearchScreen> createState() => _SearchScreenState();
}

class _SearchScreenState extends State<SearchScreen> {
  final _c = ChatController.instance;
  final _text = TextEditingController();
  final _scroll = ScrollController();
  List<String> _ideas = _builtInIdeas;
  List<Map<String, dynamic>> _top = []; // the strongest confirmed discounts (like the site's home page strip)
  Timer? _tick;
  int _turnCount = 0;
  final _speech = SpeechToText();
  bool? _speechOk; // null: not asked yet
  bool _listening = false;
  String _heard = '';

  @override
  void initState() {
    super.initState();
    _c.addListener(_changed);
    openSearchWith.addListener(_fromPrices);
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (_c.running != null && mounted) setState(() {});
    });
    Api.instance.suggestions().then((s) {
      if (s.isNotEmpty && mounted) setState(() => _ideas = s);
    }).catchError((_) {});
    Api.instance.topDeals().then((t) {
      if (t.isNotEmpty && mounted) setState(() => _top = t);
    }).catchError((_) {});
  }

  @override
  void dispose() {
    _c.removeListener(_changed);
    openSearchWith.removeListener(_fromPrices);
    _speech.cancel();
    _tick?.cancel();
    _text.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _changed() {
    if (!mounted) return;
    setState(() {});
    if (_c.turns.length != _turnCount) {
      _turnCount = _c.turns.length;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scroll.hasClients) {
          _scroll.animateTo(_scroll.position.maxScrollExtent,
              duration: const Duration(milliseconds: 300), curve: Curves.easeOut);
        }
      });
    }
  }

  Future<void> _photo() async {
    if (_c.running != null) return;
    final from = await showModalBottomSheet<ImageSource>(
      context: context,
      builder: (ctx) => SafeArea(
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          ListTile(
              leading: const Icon(Icons.photo_camera_outlined),
              title: const Text('صوّر المنتج'),
              onTap: () => Navigator.pop(ctx, ImageSource.camera)),
          ListTile(
              leading: const Icon(Icons.photo_library_outlined),
              title: const Text('اختار صورة أو سكرين شوت'),
              onTap: () => Navigator.pop(ctx, ImageSource.gallery)),
        ]),
      ),
    );
    if (from == null) return;
    try {
      // made small on the phone (like the site does in the browser): the server only passes it on
      final picked = await ImagePicker().pickImage(source: from, maxWidth: 768, maxHeight: 768, imageQuality: 82);
      if (picked == null) return;
      final bytes = await picked.readAsBytes();
      final words = _text.text;
      _text.clear();
      if (mounted) FocusScope.of(context).unfocus();
      await _c.sendPhoto(bytes, words);
    } catch (_) {
      if (mounted) toast(context, 'مقدرتش أفتح الصورة دي. جرّب صورة تانية.');
    }
  }

  /// "دوّر عليه في كل المتاجر" on a product's price page: a new chat searching that product.
  void _fromPrices() {
    final name = openSearchWith.value;
    if (name == null || !mounted) return;
    openSearchWith.value = null;
    _c.newChat();
    _c.send(name);
  }

  void _send([String? text]) {
    final t = text ?? _text.text;
    if (t.trim().isEmpty) return;
    FocusScope.of(context).unfocus();
    _text.clear();
    // written while a search runs: added to it, answered, or the next search (like the site)
    if (_c.searching) {
      _c.steer(t);
    } else if (_c.running == null) {
      _c.send(t);
    }
  }

  /// The microphone: the phone's own speech recognition writes what the shopper says (free, like the site's), and
  /// it's sent when they stop talking.
  Future<void> _mic() async {
    if (_listening) {
      await _speech.stop();
      return;
    }
    _speechOk ??= await _speech.initialize(
      onStatus: (st) {
        if ((st == 'done' || st == 'notListening') && _listening && mounted) _heardAll();
      },
      onError: (e) {
        if (!mounted) return;
        final failed = e.errorMsg != 'error_no_match' && e.errorMsg != 'error_speech_timeout';
        if (failed && _heard.isEmpty) toast(context, 'مقدرناش نسمعك. اسمح للأبلكيشن يستخدم المايك وجرّب تاني.');
        _heardAll();
      },
    );
    if (_speechOk != true) {
      _speechOk = null; // asked again next time (the shopper may allow the microphone in settings)
      if (mounted) toast(context, 'مقدرناش نسمعك. اسمح للأبلكيشن يستخدم المايك وجرّب تاني.');
      return;
    }
    _heard = '';
    setState(() => _listening = true);
    await _speech.listen(
      onResult: (r) {
        _heard = r.recognizedWords;
        _text.value = TextEditingValue(text: _heard, selection: TextSelection.collapsed(offset: _heard.length));
        if (r.finalResult) _heardAll();
      },
      listenOptions: SpeechListenOptions(
        localeId: 'ar_EG',
        partialResults: true,
        cancelOnError: true,
        listenMode: ListenMode.search,
        listenFor: const Duration(seconds: 30),
        pauseFor: const Duration(seconds: 3),
      ),
    );
  }

  void _heardAll() {
    if (!_listening) return;
    setState(() => _listening = false);
    final t = _heard.trim();
    _heard = '';
    if (t.length >= 2) _send(t);
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(
        title: const Text('Catchna', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: [
          if (_c.turns.isNotEmpty)
            IconButton(
              tooltip: 'محادثة جديدة',
              onPressed: _c.newChat,
              icon: const Icon(Icons.add_comment_outlined),
            ),
          const ThemeButton(),
          const AlertsBell(),
        ],
      ),
      body: Column(children: [
        Expanded(
          child: _c.turns.isEmpty
              ? _empty(cs)
              : ListView.builder(
                  controller: _scroll,
                  padding: const EdgeInsets.fromLTRB(12, 8, 12, 16),
                  itemCount: _c.turns.length,
                  itemBuilder: (_, i) => _turnView(_c.turns[i]),
                ),
        ),
        _composer(cs),
      ]),
    );
  }

  Widget _empty(ColorScheme cs) {
    final b = Brand.of(context);
    Widget trust(IconData icon, String text) => Padding(
          padding: const EdgeInsets.symmetric(vertical: 5),
          child: Row(children: [
            Container(
              width: 34,
              height: 34,
              decoration: BoxDecoration(color: b.soft, borderRadius: BorderRadius.circular(10)),
              child: Icon(icon, size: 18, color: b.ink),
            ),
            const SizedBox(width: 12),
            Expanded(child: Text(text, style: const TextStyle(fontWeight: FontWeight.w500))),
          ]),
        );
    return ListView(padding: const EdgeInsets.fromLTRB(20, 18, 20, 20), children: [
      Center(
        child: Container(
          width: 60,
          height: 60,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            gradient: LinearGradient(colors: [b.soft, cs.surface], begin: Alignment.topCenter, end: Alignment.bottomCenter),
          ),
          child: Icon(Icons.travel_explore_rounded, size: 32, color: cs.primary),
        ),
      ),
      const SizedBox(height: 12),
      Text('أرخص سعر لأي منتج في متاجر مصر',
          textAlign: TextAlign.center,
          style: Theme.of(context).textTheme.headlineSmall?.copyWith(fontWeight: FontWeight.w800, height: 1.3)),
      const SizedBox(height: 8),
      Text('اكتب أو قول عايز إيه بكلامك، أو صوّر المنتج. هندوّرلك في المتاجر ونتأكد من السعر من صفحة المنتج نفسها.',
          textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant, height: 1.55)),
      const SizedBox(height: 20),
      Text('جرّب تكتب', style: TextStyle(color: cs.onSurfaceVariant, fontWeight: FontWeight.w600, fontSize: 13)),
      const SizedBox(height: 8),
      Wrap(spacing: 8, runSpacing: 8, children: [
        for (final s in _ideas)
          ActionChip(
            avatar: Icon(Icons.search_rounded, size: 16, color: cs.onSurfaceVariant),
            label: Text(s),
            onPressed: () => _send(s),
          ),
      ]),
      // the app is more than this chat (mahdy 2026-12-27): the other tabs, one tap away, same as the site's home
      const SizedBox(height: 22),
      Text('وكمان في Catchna', style: TextStyle(color: cs.onSurfaceVariant, fontWeight: FontWeight.w600, fontSize: 13)),
      const SizedBox(height: 8),
      Row(children: [
        _discover(Icons.local_offer_outlined, 'العروض', 'خصومات حقيقية قسناها بنفسنا', b.deal, b.dealSoft, 1),
        const SizedBox(width: 8),
        _discover(Icons.checkroom_outlined, 'براندات مصرية', 'لبس محلي بمقاساته المتاحة', b.ink, b.soft, 3),
        const SizedBox(width: 8),
        _discover(Icons.insights_outlined, 'أسعار النهارده', 'نفس المنتج في كل المتاجر', b.info,
            b.info.withValues(alpha: .13), 2),
      ]),
      const SizedBox(height: 20),
      Card(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
          child: Column(children: [
            trust(Icons.verified_outlined, 'كل سعر بنعرضه شفناه في صفحة المتجر نفسه'),
            trust(Icons.storefront_outlined, 'أمازون ونون وجوميا وبي تك ومتاجر تانية'),
            trust(Icons.notifications_active_outlined, 'تابع السعر ونبلغك أول ما ينزل'),
          ]),
        ),
      ),
      if (_top.isNotEmpty) ...[
        const SizedBox(height: 22),
        Row(children: [
          Expanded(
            child: Text('💯 أقوى خصومات قسناها بنفسنا',
                style: TextStyle(fontWeight: FontWeight.w800, fontSize: 15, color: b.ink)),
          ),
          TextButton(onPressed: () => goToTab.value = 1, child: const Text('كل العروض')),
        ]),
        const SizedBox(height: 6),
        SizedBox(
          height: 318,
          child: ListView.separated(
            scrollDirection: Axis.horizontal,
            itemCount: _top.length,
            separatorBuilder: (_, _) => const SizedBox(width: 10),
            itemBuilder: (_, i) => SizedBox(width: 172, child: DealCard(_top[i], direct: true)),
          ),
        ),
      ],
    ]);
  }

  /// one of the home screen's "وكمان في Catchna" cards: opens that tab
  Widget _discover(IconData icon, String title, String sub, Color c, Color bg, int tab) {
    final cs = Theme.of(context).colorScheme;
    return Expanded(
      child: Material(
        color: cs.surfaceContainerLowest,
        shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(16), side: BorderSide(color: cs.outlineVariant)),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: () => goToTab.value = tab,
          child: Padding(
            padding: const EdgeInsets.fromLTRB(6, 12, 6, 10),
            child: Column(children: [
              Container(
                width: 40,
                height: 40,
                decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(12)),
                child: Icon(icon, size: 22, color: c),
              ),
              const SizedBox(height: 6),
              Text(title,
                  textAlign: TextAlign.center,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontWeight: FontWeight.w800, fontSize: 14, color: c)),
              const SizedBox(height: 2),
              Text(sub,
                  textAlign: TextAlign.center,
                  maxLines: 2,
                  style: TextStyle(fontSize: 11.5, height: 1.35, color: cs.onSurfaceVariant)),
            ]),
          ),
        ),
      ),
    );
  }

  Widget _composer(ColorScheme cs) {
    // a search running: the shopper can still write (added to it, or the next search), but not send a photo
    final busy = _c.running != null || _c.searching;
    return SafeArea(
      top: false,
      child: Container(
        padding: const EdgeInsets.fromLTRB(10, 8, 10, 8),
        decoration: BoxDecoration(color: cs.surface, border: Border(top: BorderSide(color: cs.outlineVariant))),
        child: Row(crossAxisAlignment: CrossAxisAlignment.end, children: [
          Expanded(
            child: Container(
              decoration: BoxDecoration(
                color: cs.surfaceContainer,
                borderRadius: BorderRadius.circular(26),
                border: Border.all(color: _listening ? Brand.of(context).deal : cs.outlineVariant, width: _listening ? 1.6 : 1),
              ),
              child: Row(crossAxisAlignment: CrossAxisAlignment.end, children: [
                Expanded(
                  child: TextField(
                    controller: _text,
                    minLines: 1,
                    maxLines: 4,
                    maxLength: 600,
                    textInputAction: TextInputAction.send,
                    onSubmitted: (_) => _send(),
                    decoration: InputDecoration(
                      counterText: '',
                      hintText: _listening
                          ? 'سامعك... اتكلم'
                          : busy
                              ? 'زوّد على طلبك أو اسأل وأنا بدوّر...'
                              : 'عايز تشتري إيه؟',
                      filled: false,
                      border: InputBorder.none,
                      enabledBorder: InputBorder.none,
                      focusedBorder: InputBorder.none,
                      contentPadding: const EdgeInsetsDirectional.fromSTEB(18, 14, 4, 14),
                    ),
                  ),
                ),
                IconButton(
                  onPressed: _mic,
                  isSelected: _listening,
                  style: _listening
                      ? IconButton.styleFrom(backgroundColor: Brand.of(context).deal, foregroundColor: cs.surface)
                      : null,
                  icon: Icon(_listening ? Icons.stop_rounded : Icons.mic_none_rounded),
                  tooltip: _listening ? 'وقّف التسجيل' : 'اتكلم بدل ما تكتب',
                ),
                IconButton(
                  onPressed: busy ? null : _photo,
                  icon: const Icon(Icons.photo_camera_outlined),
                  tooltip: 'دوّر بصورة المنتج',
                ),
              ]),
            ),
          ),
          const SizedBox(width: 8),
          SizedBox(
            width: 52,
            height: 52,
            child: IconButton.filled(
              onPressed: _send,
              icon: const Icon(Icons.arrow_upward_rounded),
              tooltip: busy ? 'ابعت' : 'دوّر',
            ),
          ),
        ]),
      ),
    );
  }

  Widget _turnView(Turn t) {
    final cs = Theme.of(context).colorScheme;
    return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      Align(
        alignment: AlignmentDirectional.centerEnd,
        child: Container(
          margin: const EdgeInsets.symmetric(vertical: 8),
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
          constraints: const BoxConstraints(maxWidth: 320),
          decoration: BoxDecoration(color: cs.primary, borderRadius: BorderRadius.circular(18)),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, mainAxisSize: MainAxisSize.min, children: [
            if (t.photo != null)
              Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: ClipRRect(
                    borderRadius: BorderRadius.circular(12),
                    child: Image.memory(t.photo!, height: 180, fit: BoxFit.cover, gaplessPlayback: true)),
              ),
            if (t.said.isNotEmpty) Text(t.said, style: TextStyle(color: cs.onPrimary)),
            if (t.saw != null) Text('شايف في الصورة: ${t.saw}', style: TextStyle(color: cs.onPrimary, fontSize: 13)),
            if (t.look != null)
              InkWell(
                onTap: () => openBrandsLook.value = t.look, // the app's own brands tab
                child: Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text('شوف حاجات شبهها من البراندات المصرية ←',
                      style: TextStyle(
                          color: cs.onPrimary, fontWeight: FontWeight.w700, decoration: TextDecoration.underline)),
                ),
              ),
          ]),
        ),
      ),
      if (t.steerNote != null)
        _hint(t.steerNote!)
      else if (t.error != null) ...[
        // what we understood and the offers already checked stay above the error, like on the site
        if (t.reply.isNotEmpty) _sum(t.reply),
        if (t.early != null) ..._early(t.early!).skip(1),  // (without "still searching": it stopped)
        _box(cs.errorContainer, Text(t.error!, style: TextStyle(color: cs.onErrorContainer))),
      ] else if (t.d == null) ...[
        if (t.reply.isNotEmpty) _sum(t.reply),
        if (t.early != null) ..._early(t.early!),
        _live(t),
      ] else
        ..._answer(t),
    ]);
  }

  Widget _box(Color bg, Widget child) => Container(
        margin: const EdgeInsets.only(bottom: 8),
        padding: const EdgeInsets.all(12),
        decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(14)),
        child: child,
      );

  Widget _sum(String text) {
    final cs = Theme.of(context).colorScheme;
    return _box(
        cs.secondaryContainer,
        Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Icon(Icons.auto_awesome, size: 18, color: cs.onSecondaryContainer),
          const SizedBox(width: 8),
          Expanded(child: Text(text, style: TextStyle(color: cs.onSecondaryContainer, height: 1.5))),
        ]));
  }

  /// Back for the same thing (site: revisitBox): follow the cheapest offer's price instead of checking again.
  Widget _revisitBox(List<Map<String, dynamic>> all) {
    final i = Revisit.cheapestExact(all);
    if (i < 0) return const SizedBox.shrink();
    final p = all[i], url = p['url']?.toString();
    final s = Session.instance;
    return ListenableBuilder(
      listenable: s,
      builder: (context, _) {
        if (all.any((o) => o['url'] != url && s.watched.containsKey(o['url']?.toString()))) {
          return const SizedBox.shrink();
        }
        final cs = Theme.of(context).colorScheme;
        if (s.watched.containsKey(url)) {
          return _box(cs.secondaryContainer,
              const Text('✓ بتتابع سعره، وهنبلّغك أول ما ينزل. تقدر تشوف اللي بتتابعه من الجرس فوق.'));
        }
        return _box(
            cs.secondaryContainer,
            Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(Revisit.boxText(p), style: const TextStyle(height: 1.5)),
              const SizedBox(height: 8),
              Row(children: [
                Expanded(
                    child: Text('${money(asNum(p['price']))} في ${p['store'] ?? ''}',
                        style: const TextStyle(fontWeight: FontWeight.w700))),
                FollowButton(offer: p),
              ]),
            ]));
      },
    );
  }

  Widget _hint(String text, {bool warn = false}) {
    final cs = Theme.of(context).colorScheme;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Text(text, style: TextStyle(fontSize: 13, color: warn ? (Theme.of(context).brightness == Brightness.dark ? const Color(0xFFFCD34D) : const Color(0xFF9A4D00)) : cs.onSurfaceVariant)),
    );
  }

  Widget _live(Turn t) {
    final secs = _c.running == t ? _c.watch.elapsed.inSeconds : null;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 8),
      child: Row(children: [
        const SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2.4)),
        const SizedBox(width: 10),
        Expanded(child: Text('${t.status}${secs != null ? '  ${arNum(secs)} ث' : ''}')),
      ]),
    );
  }

  List<Widget> _early(Map<String, dynamic> d) {
    final res = (d['results'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
    return [
      _hint((d['note'] ?? 'أول عروض من المتاجر الكبيرة، أسعارها متأكد منها. لسه بدور في باقي المتاجر...').toString()),
      for (var i = 0; i < res.length; i++) OfferCard(offer: res[i], index: i, rank: i),
    ];
  }

  Widget _chips(List<String> items, {String? extra}) => Padding(
        padding: const EdgeInsets.only(bottom: 8),
        child: Wrap(spacing: 8, runSpacing: 8, children: [
          for (final o in items)
            ActionChip(label: Text(o), onPressed: _c.running == null ? () => _send(o) : null),
          if (extra != null)
            ActionChip(
              avatar: const Icon(Icons.bolt_rounded, size: 18),
              label: Text(extra),
              onPressed: _c.running == null ? () => _send(extra) : null,
            ),
        ]),
      );

  List<String> _strings(dynamic v) => (v as List? ?? []).map((e) => e.toString()).toList();

  List<Widget> _answer(Turn t) {
    final d = t.d!;
    final action = d['action'] ?? 'search';
    if (action == 'answer') {
      return [
        _sum(d['answer']?.toString() ?? ''),
        if (d['table'] is Map) _table(d['table'] as Map),
        _chips(_strings(d['suggestions'])),
      ];
    }
    if (action == 'recommend') {
      final recs = (d['recommendations'] as List? ?? []).whereType<Map>().toList();
      final over = _strings(d['over_budget']);
      return [
        _sum(d['answer']?.toString() ?? ''),
        for (final r in recs)
          Card(
            elevation: 0,
            margin: const EdgeInsets.only(bottom: 8),
            child: ListTile(
              title: Text(r['name']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w700)),
              subtitle: Text([r['tier'], r['why']].where((x) => x != null && '$x'.isNotEmpty).join('، ')),
              trailing: FilledButton.tonal(
                onPressed: _c.running == null ? () => _send('دوّرلي على سعر ${r['name']}') : null,
                child: const Text('شوف سعره'),
              ),
            ),
          ),
        if (over.isNotEmpty) _hint('أغلى من ميزانيتك: ${over.join('، ')}'),
        _chips(_strings(d['suggestions']),
            extra: recs.length > 1 ? 'دوّرلي على أسعار ${recs.map((r) => r['name']).join(' و')}' : null),
      ];
    }
    if (action == 'ask') {
      return [
        _box(Theme.of(context).colorScheme.surfaceContainerHigh, Text(d['question']?.toString() ?? '')),
        _chips(_strings(d['options']), extra: d['outage'] == true ? null : 'دوّرلي على طول'),
      ];
    }
    return _searchAnswer(t, d);
  }

  List<Widget> _searchAnswer(Turn t, Map<String, dynamic> d) {
    final all = (d['results'] as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
    final indexed = [for (var i = 0; i < all.length; i++) (i, all[i])];
    // alternatives (another model than the one asked for) always after the exact offers
    // the stores with a branch where the shopper asked ("فرع في دمياط") first, alternatives last (like the site)
    final exact = indexed.where((x) => x.$2['alternative'] != true);
    final ordered = [
      ...exact.where((x) => (x.$2['branch'] ?? '').toString().isNotEmpty),
      ...exact.where((x) => (x.$2['branch'] ?? '').toString().isEmpty),
      ...indexed.where((x) => x.$2['alternative'] == true)
    ];
    final alts = all.where((p) => p['alternative'] == true).length;
    final onlyAlts = alts > 0 && alts == all.length;
    final pending = d['pending'] == true;
    final otherSize = all.any((p) => p['other_size'] == true);
    final otherModel = all.any((p) => p['other_model'] == true);
    final q = (d['request'] ?? d['query'] ?? '').toString();
    final noon = pending ? const <Map>[] : (d['noon'] as List? ?? []).whereType<Map>().toList();
    final unchecked = (d['unchecked'] as List? ?? []).length;
    final checked = asNum(d['candidates_checked'])?.toInt() ?? 0;
    String meta;
    if (pending) {
      meta = 'لحد دلوقتي اتأكدنا من ${countAr(all.length, 'عرض')}، ولسه بنراجع باقي المتاجر';
    } else if (all.isEmpty && unchecked > 0) {
      meta = 'راجعنا ${countAr(checked, 'منتج')} ولقينا ${arNum(unchecked)} ممكن يناسبوا، بس مقدرناش نتأكد من سعرهم دلوقتي';
    } else if (all.isEmpty && checked > 0 && (asNum(d['sold_out_dropped'])?.toInt() ?? 0) > 0) {
      meta = 'راجعنا ${countAr(checked, 'منتج')}، واللي يناسب منهم خلصان${(d['options'] ?? '').toString().isNotEmpty ? ' أو المقاس مش متاح' : ''}';
    } else if (all.isEmpty && checked > 0) {
      meta = 'راجعنا ${countAr(checked, 'منتج')} ومالقيناش منهم حاجة مناسبة لطلبك بالظبط';
    } else {
      meta = all.isEmpty ? 'ملقيناش عروض سعرها متأكد منه دلوقتي' : '${countAr(all.length, 'عرض')} سعرهم متأكد منه';
    }
    return [
      if (d['demo'] == true) _hint('وضع تجريبي: نتايج من صفحات عينة مش أسعار حقيقية', warn: true),
      if ((d['region_note'] ?? '').toString().isNotEmpty) _hint(d['region_note'].toString(), warn: true),
      if ((d['understood'] ?? '').toString().isNotEmpty)
        _box(Theme.of(context).colorScheme.surfaceContainerHigh, Text(d['understood'].toString())),
      _hint(meta),
      if (onlyAlts && pending)
        _hint('لسه بندوّر على المطلوب بالظبط. دي أقرب بدائل لقيناها لحد دلوقتي، متعلم على كل واحدة إنها بديل:'),
      if (onlyAlts && !pending)
        _hint(
            otherSize
                ? 'مفيش السعة اللي طلبتها متاحة بسعر مؤكد دلوقتي. دي نفس الموديل بسعة تانية${otherModel ? ' وموديلات قريبة' : ''}، متعلم على كل واحدة إنها بديل:'
                : 'مفيش تطابق مؤكد للموديل ده. دي بدائل قريبة متعلم على كل واحدة إنها بديل:',
            warn: true),
      if (d['revisit'] == true && !pending) _revisitBox(all),
      for (var r = 0; r < ordered.length; r++)
        OfferCard(offer: ordered[r].$2, index: ordered[r].$1, rank: r, query: q),
      if ((d['summary'] ?? '').toString().isNotEmpty) _sum(d['summary'].toString()),
      if (!pending && ChatController.compareTable(d) != null) ...[
        _hint('مقارنة بين أحسن ${(ChatController.compareTable(d)!['columns'] as List).length - 1}'),
        _table(ChatController.compareTable(d)!),
        if ((d['compare']['pick'] ?? '').toString().isNotEmpty) _hint(d['compare']['pick'].toString()),
        if (d['compare']['from_pages'] == true) _hint('المواصفات من صفحات المتاجر نفسها.'),
      ],
      if (pending) ...[
        _hint('لسه بدور في باقي المتاجر، ولو لقيت عروض تانية هتظهر هنا لوحدها.'),
        if (t.running) _live(t),
      ],
      if (noon.isNotEmpty) _noon(noon),
      if (d['review_failed'] == true && q.isNotEmpty) _chips(const [], extra: q),
      if (d['more_stores'] == true && all.isNotEmpty && !pending)
        Padding(
          padding: const EdgeInsets.only(bottom: 8),
          child: OutlinedButton.icon(
            onPressed: t.moreBusy ? null : () => _c.more(t),
            icon: t.moreBusy
                ? const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2))
                : const Icon(Icons.storefront_outlined),
            label: Text(t.moreBusy ? t.moreStatus : 'دوّر في متاجر أكتر'),
          ),
        ),
      if (!t.moreBusy && t.moreStatus.isNotEmpty) _hint(t.moreStatus, warn: true),
      if (!pending && (d['ask_after'] ?? '').toString().isNotEmpty)
        _box(Theme.of(context).colorScheme.surfaceContainerHigh, Text(d['ask_after'].toString())),
      if (!pending) _chips(_strings(d['suggestions'])),
    ];
  }

  Widget _noon(List<Map> items) {
    final cs = Theme.of(context).colorScheme;
    return _box(
      cs.surfaceContainerHigh,
      Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        const Text('كمان على نون', style: TextStyle(fontWeight: FontWeight.w700)),
        Text('السعر على موقع نون، إحنا مش متأكدين منه فمش بنكتبه',
            style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
        for (final x in items)
          ListTile(
            contentPadding: EdgeInsets.zero,
            leading: ClipRRect(
              borderRadius: BorderRadius.circular(8),
              child: Container(color: Colors.white, child: StoreImage(x['image']?.toString(), size: 44)),
            ),
            title: Text(x['title']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
            subtitle: const Text('شوف السعر على نون ↗'),
            onTap: () {
              final go = x['go']?.toString() ?? '';
              if (go.isNotEmpty) openLink(context, go.startsWith('http') ? go : '$apiBase$go');
            },
          ),
      ]),
    );
  }

  Widget _table(Map tb) {
    final cols = _strings(tb['columns']);
    final rows = (tb['rows'] as List? ?? []).map(_strings).toList();
    if (cols.isEmpty) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        child: DataTable(
          headingRowHeight: 40,
          columns: [for (final c in cols) DataColumn(label: Text(c, style: const TextStyle(fontWeight: FontWeight.w700)))],
          rows: [
            for (final r in rows)
              DataRow(cells: [for (var i = 0; i < cols.length; i++) DataCell(Text(i < r.length ? r[i] : ''))])
          ],
        ),
      ),
    );
  }
}
