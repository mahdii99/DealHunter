// The chat search, like the site's: the shopper writes what they want, the agent asks, recommends or searches, and
// the checked offers appear while the search goes on (POST /api/chat/stream).
import 'dart:async';
import 'dart:typed_data';

import 'package:image_picker/image_picker.dart';

import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../session.dart';
import '../theme.dart';
import 'brands.dart';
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
    return [d['understood'], d['summary'], if (top.isNotEmpty) 'Shown: $top', d['ask_after']]
        .where((x) => x != null && x.toString().isNotEmpty)
        .join(' ');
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
  Timer? _tick;
  int _turnCount = 0;

  @override
  void initState() {
    super.initState();
    _c.addListener(_changed);
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (_c.running != null && mounted) setState(() {});
    });
    Api.instance.suggestions().then((s) {
      if (s.isNotEmpty && mounted) setState(() => _ideas = s);
    }).catchError((_) {});
  }

  @override
  void dispose() {
    _c.removeListener(_changed);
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

  void _send([String? text]) {
    final t = text ?? _text.text;
    if (t.trim().isEmpty || _c.running != null) return;
    FocusScope.of(context).unfocus();
    _text.clear();
    _c.send(t);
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

  Widget _empty(ColorScheme cs) => ListView(padding: const EdgeInsets.all(24), children: [
        const SizedBox(height: 24),
        Icon(Icons.travel_explore_rounded, size: 56, color: cs.primary),
        const SizedBox(height: 16),
        Text('أرخص سعر لأي منتج في متاجر مصر',
            textAlign: TextAlign.center, style: Theme.of(context).textTheme.headlineSmall?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 8),
        Text('اكتب عايز إيه بكلامك، وهندوّرلك في المتاجر ونتأكد من السعر من صفحة المنتج نفسها.',
            textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
        const SizedBox(height: 24),
        Wrap(alignment: WrapAlignment.center, spacing: 8, runSpacing: 8, children: [
          for (final s in _ideas) ActionChip(label: Text(s), onPressed: () => _send(s)),
        ]),
      ]);

  Widget _composer(ColorScheme cs) {
    final busy = _c.running != null;
    return SafeArea(
      top: false,
      child: Container(
        padding: const EdgeInsets.fromLTRB(12, 8, 12, 8),
        decoration: BoxDecoration(color: cs.surface, border: Border(top: BorderSide(color: cs.outlineVariant))),
        child: Row(children: [
          Expanded(
            child: TextField(
              controller: _text,
              enabled: !busy,
              minLines: 1,
              maxLines: 4,
              maxLength: 600,
              textInputAction: TextInputAction.send,
              onSubmitted: (_) => _send(),
              decoration: InputDecoration(
                counterText: '',
                hintText: busy ? 'استنى لحد ما أخلص البحث...' : 'عايز تشتري إيه؟',
                filled: true,
                border: OutlineInputBorder(borderRadius: BorderRadius.circular(24), borderSide: BorderSide.none),
                contentPadding: const EdgeInsets.symmetric(horizontal: 18, vertical: 12),
              ),
            ),
          ),
          IconButton(
            onPressed: busy ? null : _photo,
            icon: const Icon(Icons.photo_camera_outlined),
            tooltip: 'دوّر بصورة المنتج',
          ),
          IconButton.filled(
            onPressed: busy ? null : _send,
            icon: const Icon(Icons.search_rounded),
            tooltip: 'دوّر',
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
      if (t.error != null) ...[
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
      for (var r = 0; r < ordered.length; r++)
        OfferCard(offer: ordered[r].$2, index: ordered[r].$1, rank: r, query: q),
      if ((d['summary'] ?? '').toString().isNotEmpty) _sum(d['summary'].toString()),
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
