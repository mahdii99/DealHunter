// Test builds from GitHub (the APK on the app-latest release) tell the tester when a newer build is out.
// Store builds don't: Google Play and the App Store update the app themselves.
import 'dart:convert';

import 'package:http/http.dart' as http;

const String buildSha = String.fromEnvironment('BUILD_SHA');
const bool githubBuild = String.fromEnvironment('UPDATES') == 'github';
const String _release = 'https://api.github.com/repos/mahdii99/DealHunter/releases/tags/app-latest';
const String apkUrl = 'https://github.com/mahdii99/DealHunter/releases/download/app-latest/ScoutMM.apk';

/// True when the app-latest release was built from another commit than this app.
Future<bool> newerBuild() async {
  if (!githubBuild || buildSha.isEmpty) return false;
  try {
    final r = await http.get(Uri.parse(_release), headers: {'Accept': 'application/vnd.github+json'})
        .timeout(const Duration(seconds: 15));
    if (r.statusCode != 200) return false;
    final sha = (jsonDecode(r.body) as Map)['target_commitish']?.toString() ?? '';
    return sha.length >= 7 && sha != buildSha;
  } catch (_) {
    return false;
  }
}
