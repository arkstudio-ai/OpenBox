import 'package:dio/dio.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/providers.dart';
import '../models/store.dart';

/// `/api/stores` reads. The workspace scope rides on the shared Dio's
/// `X-Workspace-Id` header.
class StoreApi {
  StoreApi(this._dio);

  final Dio _dio;

  /// The workspace's store, at most one.
  Future<Store?> current() async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/stores');
    final items = resp.data?['items'];
    if (items is! List || items.isEmpty) return null;
    final first = items.first;
    return first is Map<String, dynamic> ? Store.fromJson(first) : null;
  }
}

final storeApiProvider = Provider<StoreApi>(
  (ref) => StoreApi(ref.watch(apiDioProvider)),
);
