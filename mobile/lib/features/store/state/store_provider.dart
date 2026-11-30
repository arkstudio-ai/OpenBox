import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/auth_store.dart';
import '../../workspace/state/active_workspace_store.dart';
import '../api/store_api.dart';
import '../models/store.dart';

/// The active workspace's store; null until the owner has named one.
final storeProvider = FutureProvider<Store?>((ref) async {
  ref.watch(authProvider.select((a) => a.userId));
  final workspaceId = ref.watch(
    activeWorkspaceProvider.select((s) => s.valueOrNull?.currentId),
  );
  if (workspaceId == null) return null;
  return ref.watch(storeApiProvider).current();
});
