import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/events/bus.dart';
import '../../../shared/models/json.dart';
import '../../../shared/models/project.dart';
import '../../../shared/models/session.dart';
import '../../../shared/ws/ws_client.dart';
import '../api/workspace_api.dart';
import 'active_workspace_store.dart';

/// Sessions + projects for the sidebar/drawer, kept fresh via WS events
/// (web `useWorkspaceEvents` invalidates on `session.*` and `__connected`;
/// here title/status patch in place and structural events refetch).
class WorkspaceData {
  const WorkspaceData({this.projects = const [], this.sessions = const []});

  final List<Project> projects;
  final List<Session> sessions;

  Session? sessionById(String id) {
    for (final s in sessions) {
      if (s.id == id) return s;
    }
    return null;
  }

  Project? projectById(String? id) {
    if (id == null) return null;
    for (final p in projects) {
      if (p.id == id) return p;
    }
    return null;
  }
}

class WorkspaceController extends AsyncNotifier<WorkspaceData> {
  StreamSubscription<WsEvent>? _sub;
  StreamSubscription<AppEvent>? _busSub;

  @override
  Future<WorkspaceData> build() async {
    final workspaceId = ref
        .watch(activeWorkspaceProvider)
        .valueOrNull
        ?.currentId;
    if (workspaceId == null) return const WorkspaceData();
    unawaited(_sub?.cancel());
    _sub = ref.watch(wsClientProvider).events.listen(_onWsEvent);
    unawaited(_busSub?.cancel());
    // Cross-feature signal: chat emits after first-send session creation.
    _busSub = ref
        .watch(appEventBusProvider)
        .on('workspace.refresh')
        .listen((_) => unawaited(refresh()));
    ref.onDispose(() {
      unawaited(_sub?.cancel());
      unawaited(_busSub?.cancel());
    });
    return _fetch();
  }

  Future<WorkspaceData> _fetch() async {
    final api = ref.read(workspaceApiProvider);
    final results = await Future.wait([api.listProjects(), api.listSessions()]);
    return WorkspaceData(
      projects: results[0] as List<Project>,
      sessions: (results[1] as List<Session>)
        ..sort((a, b) => b.updatedAt.compareTo(a.updatedAt)),
    );
  }

  Future<void> refresh() async {
    state = AsyncData(await _fetch());
  }

  void _onWsEvent(WsEvent event) {
    switch (event.type) {
      case '__connected':
        unawaited(refresh());
      case 'session.title':
        _patchSession(
          event.sessionId,
          (s) => s.copyWith(title: asString(event.data['title']) ?? s.title),
        );
      case 'session.deleted':
        final id = event.sessionId;
        if (id != null &&
            event.data['workspaceId'] ==
                ref.read(activeWorkspaceProvider).valueOrNull?.currentId) {
          _removeSessions({id});
        }
      case 'session.status':
        // Reconnect already fetches the complete list. In particular, an
        // unknown historical/subagent session must not start another fetch.
        if (event.data['recovery'] == true) return;
        _patchSession(
          event.sessionId,
          (s) => s.copyWith(
            status: sessionStatusFrom(asString(event.data['status'])),
          ),
        );
    }
  }

  void _patchSession(String? id, Session Function(Session) update) {
    final data = state.valueOrNull;
    if (data == null || id == null) return;
    if (!data.sessions.any((s) => s.id == id)) {
      // Unknown session (created elsewhere) → pull the fresh list.
      unawaited(refresh());
      return;
    }
    final sessions = [
      for (final s in data.sessions)
        if (s.id == id) update(s) else s,
    ];
    state = AsyncData(
      WorkspaceData(projects: data.projects, sessions: sessions),
    );
  }

  /// Create + return a session; the caller navigates to it.
  Future<Session> createSession({
    String? projectId,
    String model = '',
    String agent = 'build',
  }) async {
    final session = await ref
        .read(workspaceApiProvider)
        .createSession(projectId: projectId, model: model, agent: agent);
    await refresh();
    return session;
  }

  void _removeSessions(Set<String> ids) {
    final current = state.valueOrNull;
    if (current == null) return;
    state = AsyncData(
      WorkspaceData(
        projects: current.projects,
        sessions: current.sessions
            .where((session) => !ids.contains(session.id))
            .toList(),
      ),
    );
  }

  Future<({List<String> deleted, List<String> failed})> deleteSessions(
    List<String> ids,
  ) async {
    final scope = ref.read(activeWorkspaceProvider).valueOrNull?.currentId;
    final result = await ref.read(workspaceApiProvider).deleteSessions(ids);
    if (scope == ref.read(activeWorkspaceProvider).valueOrNull?.currentId) {
      _removeSessions(result.deleted.toSet());
    }
    return result;
  }

  Future<void> deleteSession(String id) async {
    await ref.read(workspaceApiProvider).deleteSession(id);
    await refresh();
  }

  Future<void> renameSession(String id, String title) async {
    await ref.read(workspaceApiProvider).renameSession(id, title);
    await refresh();
  }

  Future<void> createProject(String name) async {
    await ref.read(workspaceApiProvider).createProject(name);
    await refresh();
  }

  Future<String?> deleteProject(String id) async {
    final directory = await ref.read(workspaceApiProvider).deleteProject(id);
    await refresh();
    return directory;
  }
}

final workspaceProvider =
    AsyncNotifierProvider<WorkspaceController, WorkspaceData>(
      WorkspaceController.new,
    );

/// The project new chats land in (web `useWorkspaceUi.selectedProject`).
final selectedProjectProvider = StateProvider<String?>((ref) => null);
