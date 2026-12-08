import 'package:dio/dio.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../../shared/api/providers.dart';
import '../../shared/config/env.dart';
import '../../shared/notifications/system_notifications.dart';

typedef AndroidRelease = ({String version, int build});

final androidDownloadPage = Uri.parse('${Env.productionBase}/#download');
final _manifestUrl = Uri.parse(
  '${Env.productionBase}/api/downloads/android/latest.json',
);
final _versionPattern = RegExp(r'^\d+\.\d+\.\d+$');

bool get hasAndroidUpdates =>
    !kIsWeb &&
    defaultTargetPlatform == TargetPlatform.android &&
    Env.isProduction;

final androidUpdateProvider =
    StateNotifierProvider<AndroidUpdateController, AndroidRelease?>((ref) {
      final client = Dio(
        BaseOptions(
          connectTimeout: const Duration(seconds: 4),
          receiveTimeout: const Duration(seconds: 4),
          followRedirects: false,
        ),
      );
      ref.onDispose(() => client.close(force: true));
      return AndroidUpdateController(
        prefs: ref.read(prefsProvider),
        installedVersion: ref.read(systemNotificationsProvider).readAppVersion,
        fetchManifest: () async =>
            (await client.getUri<Object?>(_manifestUrl)).data,
      );
    });

class AndroidUpdateController extends StateNotifier<AndroidRelease?> {
  AndroidUpdateController({
    required this._prefs,
    required this._installedVersion,
    required this._fetchManifest,
    DateTime Function()? now,
  }) : _now = now ?? DateTime.now,
       super(null);

  static const checkInterval = Duration(hours: 6);
  static const laterInterval = Duration(hours: 24);
  static const _releaseKey = 'android-update:latest';

  final SharedPreferences _prefs;
  final Future<String?> Function() _installedVersion;
  final Future<Object?> Function() _fetchManifest;
  final DateTime Function() _now;
  Future<AndroidRelease>? _request;
  int? _installedBuild;
  DateTime? _lastAttempt;

  bool _recent(int? timestamp, Duration interval) {
    if (timestamp == null) return false;
    final age = _now().difference(
      DateTime.fromMillisecondsSinceEpoch(timestamp),
    );
    return !age.isNegative && age < interval;
  }

  AndroidRelease? _cachedRelease() {
    final cache = _prefs.getStringList(_releaseKey);
    if (cache == null || cache.length != 3) return null;
    final timestamp = int.tryParse(cache[2]);
    return _recent(timestamp, checkInterval)
        ? _parse(cache[0], int.tryParse(cache[1]))
        : null;
  }

  static AndroidRelease? _parse(Object? version, Object? build) =>
      version is String &&
          _versionPattern.hasMatch(version) &&
          build is int &&
          build > 0
      ? (version: version, build: build)
      : null;

  Future<AndroidRelease> _loadLatest() async {
    _lastAttempt = _now();
    final body = await _fetchManifest();
    final release = body is Map ? _parse(body['version'], body['build']) : null;
    if (release == null) throw const FormatException('Invalid Android release');
    await _prefs.setStringList(_releaseKey, [
      release.version,
      release.build.toString(),
      _now().millisecondsSinceEpoch.toString(),
    ]);
    return release;
  }

  Future<AndroidRelease?> check({bool manual = false}) async {
    try {
      final installed = _installedBuild ??= int.tryParse(
        (await _installedVersion() ?? '').split('+').last,
      );
      if (installed == null || installed <= 0) {
        throw const FormatException('Missing installed Android build');
      }
      final cached = manual ? null : _cachedRelease();
      if (cached == null &&
          !manual &&
          _request == null &&
          _recent(
            _lastAttempt?.millisecondsSinceEpoch,
            const Duration(minutes: 1),
          )) {
        return null;
      }
      final release =
          cached ??
          await (_request ??= _loadLatest().whenComplete(
            () => _request = null,
          ));
      final newer = release.build > installed ? release : null;
      if (mounted) {
        state = !manual && newer != null && !_isDeferred(newer) ? newer : null;
      }
      return newer;
    } on Exception {
      if (manual) rethrow;
      return null;
    }
  }

  String _laterKey(AndroidRelease release) =>
      'android-update:later:${release.build}';

  bool _isDeferred(AndroidRelease release) =>
      _recent(_prefs.getInt(_laterKey(release)), laterInterval);

  bool takePrompt(AndroidRelease release) {
    if (state != release || _isDeferred(release)) return false;
    state = null;
    return true;
  }

  Future<void> defer(AndroidRelease release) async {
    if (mounted && state == release) state = null;
    await _prefs.setInt(_laterKey(release), _now().millisecondsSinceEpoch);
  }
}
