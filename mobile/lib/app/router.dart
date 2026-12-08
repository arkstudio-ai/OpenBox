import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../features/app_update/android_update.dart';
import '../features/app_update/android_update_widgets.dart';
import '../features/auth/login_page.dart';
import '../features/auth/register_page.dart';
import '../features/billing/api/billing_api.dart';
import '../features/billing/billing_screen.dart';
import '../features/billing/checkout_link.dart';
import '../features/chat/api/assistant_api.dart';
import '../features/chat/assistant_screen.dart';
import '../features/chat/chat_screen.dart';
import '../features/chat/empty_chat_screen.dart';
import '../features/chat/state/assistant_controller.dart';
import '../features/chat/state/chat_session_controller.dart';
import '../features/chat/state/config_providers.dart';
import '../features/chat/state/stream_store.dart';
import '../features/chat/widgets/assistant_tasks.dart';
import '../features/chat/widgets/assistant_tour.dart';
import '../features/chat/widgets/composer/composer.dart' show ComposerDraft;
import '../features/chat/widgets/composer/resource_slot.dart';
import '../features/cron/cron_screen.dart';
import '../features/first_video/making_page.dart';
import '../features/first_video/photo_page.dart';
import '../features/first_video/result_page.dart';
import '../features/first_video/shop_page.dart';
import '../features/first_video/template_page.dart';
import '../features/inbox/inbox_screen.dart';
import '../features/inbox/topic_screen.dart';
import '../features/landing/landing_page.dart';
import '../features/legal/legal_page.dart';
import '../features/onboarding/state/onboarding_store.dart';
import '../features/onboarding/widgets/intro_banner_page.dart';
import '../features/resources/resources_screen.dart';
import '../features/resources/utils/upload_flow.dart';
import '../features/resources/widgets/resource_mention_section.dart';
import '../features/settings/settings_screen.dart';
import '../features/skills/skills_screen.dart';
import '../features/voice/widgets/voice_call_button.dart';
import '../features/workbench/workbench_screen.dart';
import '../features/workbench/workbench_surface_page.dart';
import '../features/workspace/invite_screen.dart';
import '../features/workspace/state/active_workspace_store.dart';
import '../features/workspace/state/workspace_store.dart';
import '../shared/api/assistant_profile.dart';
import '../shared/api/auth_store.dart';
import '../shared/api/first_video_entry.dart';
import '../shared/api/ui_mode_store.dart';
import '../shared/i18n/i18n.dart';
import '../shared/models/session.dart';
import '../shared/router/paths.dart';
import 'admin_route.dart';
import 'assistant_session_entry.dart';
import 'auth_center_route.dart';
import 'auth_redirect.dart';
import 'chat_location.dart';
import 'home_anchor.dart';
import 'knowledge_routes.dart';
import 'light_routes.dart';
import 'workspace_shell.dart';

/// Route table (web `app/router/router.tsx` + guards). Mobile addition:
/// `/app/w/:sessionId` is the routed workbench panel.
class _AuthRefresh extends ChangeNotifier {
  _AuthRefresh(Ref ref) {
    ref.listen<AuthState>(authProvider, (_, _) => notifyListeners());
    // The interface mode decides which home `/app` and the tabs resolve to;
    // a late answer from the server (or the Settings switch) re-routes.
    ref.listen(
      uiModeProvider.select((s) => (s.mode, s.ready)),
      (_, _) => notifyListeners(),
    );
    ref.listen<AsyncValue<ActiveWorkspaceState>>(activeWorkspaceProvider, (
      before,
      after,
    ) {
      // A cold launch may be waiting behind the workspace error/retry gate.
      if (after.hasValue && before?.valueOrNull != after.valueOrNull) {
        notifyListeners();
      }
    });
  }
}

final routerProvider = Provider<GoRouter>((ref) {
  final refresh = _AuthRefresh(ref);
  ref.onDispose(refresh.dispose);
  return HomeAnchoredRouter(
    light: () => ref.read(uiModeProvider).isLight,
    // Explicit deep links keep their destination. A normal launch restores
    // the account's last chat once its workspace membership is known.
    initialLocation: Paths.landing,
    refreshListenable: refresh,
    redirect: (context, state) async {
      final checkout = nativeCheckoutDestination(state.uri);
      if (checkout != null) return checkout;
      final auth = ref.read(authProvider);
      if (auth.isAuthenticated && !ref.read(uiModeProvider).ready) {
        await ref.read(uiModeProvider.notifier).whenLoaded();
        if (ref.read(authProvider).userId != auth.userId ||
            !ref.read(uiModeProvider).ready) {
          return null;
        }
      }
      final redirect = authRedirect(
        auth: auth,
        location: state.matchedLocation,
        uri: state.uri,
        introSeen: () => ref.read(introSeenProvider),
        firstVideoEntry: () => ref.read(firstVideoEntryProvider),
        uiMode: () => ref.read(uiModeProvider).mode,
      );
      final returningHome =
          state.matchedLocation == Paths.landing ||
          state.matchedLocation == Paths.intro ||
          ((state.matchedLocation == Paths.login ||
                  state.matchedLocation == Paths.register) &&
              !state.uri.queryParameters.containsKey('redirect'));
      if (redirect != Paths.app || !returningHome || !auth.isAuthenticated) {
        return redirect;
      }
      if (!ref.read(chatLocationStoreProvider).hasSavedChat(auth.userId)) {
        return redirect;
      }
      try {
        final workspace = await ref.read(activeWorkspaceProvider.future);
        if (ref.read(authProvider).userId != auth.userId) return null;
        final workspaceId = workspace.currentId;
        if (workspaceId != null) {
          return ref.read(chatLocationStoreProvider).read((
                userId: auth.userId,
                workspaceId: workspaceId,
              )) ??
              redirect;
        }
      } catch (_) {
        // WorkspaceBootstrap owns the offline/error gate and its retry.
        return null;
      }
      return redirect;
    },
    routes: [
      GoRoute(
        path: Paths.legal,
        builder: (context, state) => const LegalPage(),
      ),
      GoRoute(
        path: '/legal/:document',
        builder: (context, state) =>
            LegalPage(document: state.pathParameters['document']),
        routes: [
          GoRoute(
            path: ':detail',
            builder: (context, state) =>
                LegalPage(document: state.pathParameters['detail']),
          ),
        ],
      ),
      GoRoute(
        path: Paths.intro,
        builder: (context, state) =>
            const AndroidUpdatePrompt(child: IntroBannerPage()),
      ),
      GoRoute(
        path: Paths.landing,
        builder: (context, state) =>
            const AndroidUpdatePrompt(child: LandingPage()),
      ),
      GoRoute(
        path: Paths.login,
        builder: (context, state) =>
            const AndroidUpdatePrompt(child: LoginPage()),
      ),
      GoRoute(
        path: Paths.register,
        builder: (context, state) =>
            const AndroidUpdatePrompt(child: RegisterPage()),
      ),
      GoRoute(
        path: '/invite/:token',
        builder: (context, state) =>
            InviteScreen(token: state.pathParameters['token'] ?? ''),
      ),
      GoRoute(
        path: Paths.app,
        builder: (context, state) =>
            const AndroidUpdatePrompt(child: _EmptyChatRoute()),
      ),
      // Light 模式 (docs `4bb0d546:docs/LIGHT_MODE_PLAN.md` §4.2): the four tabs and the
      // topic pages. Lives beside `/app`; `authRedirect` picks the home.
      lightShellRoute(resources: composerResourceSlot),
      ...lightRoutes(resources: composerResourceSlot),
      GoRoute(
        path: Paths.assistant,
        builder: (context, state) => _AssistantRoute(
          taskId: state.uri.queryParameters['task'],
          resultId: state.uri.queryParameters['result'],
          intro: state.uri.queryParameters['intro'],
        ),
      ),
      // Full screen over everything (there is no shell route, so every
      // route here is on the root navigator). Popping it collapses the call
      // into the call bar; the call goes on.
      // The call has no page of its own any more (VOICE_SEAM_PLAN §13): a
      // deep link to it lands on the assistant page, where the call sheet is.
      GoRoute(path: Paths.voice, redirect: (context, state) => Paths.assistant),
      // Guided first video (Light 模式 M1): full-screen steps on the root
      // navigator, outside the workspace shell. The bare path forwards to
      // the first step so a sign-in can land on it.
      GoRoute(
        path: Paths.firstVideo,
        redirect: (context, state) => Paths.firstVideoShop,
      ),
      GoRoute(
        path: Paths.firstVideoShop,
        builder: (context, state) => const FirstVideoShopPage(),
      ),
      GoRoute(
        path: Paths.firstVideoTemplate,
        builder: (context, state) => const FirstVideoTemplatePage(),
      ),
      GoRoute(
        path: Paths.firstVideoPhoto,
        builder: (context, state) => const FirstVideoPhotoPage(),
      ),
      GoRoute(
        path: Paths.firstVideoMaking,
        builder: (context, state) => const FirstVideoMakingPage(),
      ),
      GoRoute(
        path: Paths.firstVideoResult,
        builder: (context, state) =>
            FirstVideoResultPage(canPublish: () => _canPublish(ref)),
      ),
      GoRoute(
        path: '/app/s/:sessionId',
        builder: (context, state) {
          final sessionId = state.pathParameters['sessionId']!;
          final fromProduction =
              state.uri.queryParameters['from'] == 'production';
          return WorkspaceShell(
            sessionId: sessionId,
            returnToProduction: fromProduction,
            child: _ChatRoute(
              sessionId: sessionId,
              fromProduction: fromProduction,
              templateAsset: state.uri.queryParameters['templateAsset'],
              templateEdition: state.uri.queryParameters['reviseTemplate'],
            ),
          );
        },
      ),
      GoRoute(
        path: Paths.cron,
        builder: (context, state) => const CronScreen(),
      ),
      GoRoute(
        path: Paths.inbox,
        builder: (context, state) =>
            InboxScreen(initialCategory: state.uri.queryParameters['category']),
      ),
      GoRoute(
        path: '/app/topics/:slug',
        builder: (context, state) =>
            TopicScreen(slug: state.pathParameters['slug'] ?? ''),
      ),
      GoRoute(
        path: '/app/resources',
        builder: (context, state) => ResourcesScreen(
          initialProject: state.uri.queryParameters['project'],
        ),
      ),
      GoRoute(
        path: '/app/auth-center',
        builder: (context, state) =>
            AuthCenterRoute(jobId: state.uri.queryParameters['job']),
      ),
      GoRoute(
        path: Paths.skills,
        redirect: (context, state) =>
            state.uri.queryParameters['section'] == 'media'
            ? Uri(
                path: Paths.lightMediaTemplates,
                queryParameters: {
                  'template': ?state.uri.queryParameters['template'],
                },
              ).toString()
            : null,
        builder: (context, state) => const SkillsScreen(),
      ),
      ...knowledgeRoutes,
      GoRoute(
        path: Paths.admin,
        builder: (context, state) => const AdminRoute(),
      ),
      GoRoute(
        path: '/app/admin/:section',
        builder: (context, state) =>
            AdminRoute(section: state.pathParameters['section'] ?? 'fleet'),
      ),
      GoRoute(
        path: Paths.desktop,
        builder: (context, state) =>
            const WorkbenchSurfacePage(sessionId: '', kind: 'desktop'),
      ),
      GoRoute(
        path: '/app/billing',
        builder: (context, state) =>
            BillingScreen(checkout: checkoutPrefill(state.uri)),
        routes: [
          GoRoute(
            path: ':tab',
            builder: (context, state) => BillingScreen(
              initialTab: state.pathParameters['tab'] ?? 'purchase',
              checkout: checkoutPrefill(state.uri),
            ),
          ),
        ],
      ),
      GoRoute(
        path: '/app/settings',
        builder: (context, state) => SettingsScreen(
          initialTab: state.uri.queryParameters['tab'] ?? 'appearance',
        ),
      ),
      GoRoute(
        path: '/app/w/:sessionId',
        builder: (context, state) => WorkbenchScreen(
          sessionId: state.pathParameters['sessionId']!,
          initialTab:
              state.uri.queryParameters['tab'] ?? WorkbenchScreen.menuTab,
          initialControl: state.uri.queryParameters['control'] == '1',
        ),
      ),
    ],
  );
});

/// Publishing needs the cloud desktop, which comes with a paid plan. The
/// first-video result page asks through this seam (features never import
/// each other); anything short of a clear yes sends people to the plans.
Future<bool> _canPublish(Ref ref) async {
  try {
    final subscription = await ref.read(billingApiProvider).getSubscription();
    return subscription.planId.isNotEmpty && subscription.planId != 'free';
  } catch (_) {
    return false;
  }
}

/// The composition layer's job (§分层): the resources feature owns the data,
/// the chat composer owns the menu that shows it, and they meet here — the
/// same hand-off the web does in `routes/workspace/*`.
ComposerResourceSlot composerResourceSlot(WidgetRef ref) =>
    ComposerResourceSlot(
      mentionSection:
          (context, {required query, required projectId, required onPick}) =>
              ResourceMentionSection(
                query: query,
                projectId: projectId,
                onPick: onPick,
              ),
      pickAndUpload: (context, {required projectId}) =>
          pickAndUploadResources(context, ref, projectId: projectId),
    );

class _ChatRoute extends ConsumerWidget {
  const _ChatRoute({
    required this.sessionId,
    required this.fromProduction,
    this.templateAsset,
    this.templateEdition,
  });

  final String sessionId;
  final bool fromProduction;
  final String? templateAsset, templateEdition;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final i18n = ref.watch(i18nProvider);
    final String? prompt = switch ((templateAsset, templateEdition)) {
      (_, final String edition) when edition.isNotEmpty => i18n.t(
        'light:mediaTemplates.revisePrompt',
        vars: {'id': edition},
      ),
      (final String asset, _) when asset.isNotEmpty => i18n.t(
        'light:mediaTemplates.makePrompt',
        vars: {'id': asset},
      ),
      _ => null,
    };
    return AssistantSessionEntry(
      sessionId: sessionId,
      builder: (_) => RememberChatLocation(
        location: Paths.chat(sessionId),
        child: Consumer(
          builder: (context, ref, child) {
            if (!hasAndroidUpdates || fromProduction || prompt != null) {
              return child!;
            }
            final session = ref.watch(
              chatSessionProvider(sessionId).select(
                (s) => s.session == null
                    ? null
                    : (
                        status: s.session!.status,
                        lightEntry: s.session!.lightEntry,
                      ),
              ),
            );
            final status =
                ref.watch(
                  chatStreamProvider.select((s) => s.statusOf(sessionId)),
                ) ??
                session?.status;
            return AndroidUpdatePrompt(
              enabled:
                  session != null &&
                  session.lightEntry == null &&
                  status == SessionStatus.idle,
              child: child!,
            );
          },
          child: ChatScreen(
            sessionId: sessionId,
            resources: composerResourceSlot(ref),
            draft: prompt == null
                ? null
                : ComposerDraft(prompt, prompt.hashCode),
          ),
        ),
      ),
    );
  }
}

class _AssistantRoute extends ConsumerWidget {
  const _AssistantRoute({this.taskId, this.resultId, this.intro});
  final String? taskId;
  final String? resultId;
  final String? intro;
  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final scope = ref.watch(assistantScopeProvider);
    final voiceEnabled =
        ref.watch(appConfigProvider).valueOrNull?.voiceEnabled ?? false;
    final canShowUpdate =
        hasAndroidUpdates &&
        scope != null &&
        taskId == null &&
        resultId == null &&
        intro == null &&
        ref.watch(
          assistantControllerProvider(scope).select(
            (state) =>
                !state.sending &&
                state.snapshot?.session?.status == SessionStatus.idle,
          ),
        );
    return WorkspaceShell(
      title: assistantLabel(ref),
      actions: [
        if (scope != null) VoiceCallButton(enabled: voiceEnabled),
        if (scope != null)
          AssistantTasksButton(key: ValueKey(scope), scope: scope),
        if (scope != null)
          Builder(
            builder: (context) => IconButton(
              key: const Key('assistant-tour-button'),
              tooltip: ref.read(i18nProvider).t('chat:assistant.tour.button'),
              onPressed: () => showAssistantTour(context, ref),
              icon: const Icon(Icons.help_outline),
            ),
          ),
      ],
      child: scope == null
          ? const Center(child: CircularProgressIndicator())
          : RememberChatLocation(
              location: Paths.assistant,
              child: AndroidUpdatePrompt(
                enabled: canShowUpdate,
                child: AssistantScreen(
                  key: ValueKey(scope),
                  scope: scope,
                  taskId: taskId,
                  resultId: resultId,
                  intro: intro,
                  resources: composerResourceSlot(ref),
                ),
              ),
            ),
    );
  }
}

/// `/app` index (web `EmptyChatRoute`): the empty chat inside the shell,
/// scoped to the drawer's selected project.
class _EmptyChatRoute extends ConsumerWidget {
  const _EmptyChatRoute();

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final projectId = ref.watch(selectedProjectProvider);
    final workspace = ref.watch(workspaceProvider).valueOrNull;
    final project = workspace?.projectById(projectId);
    return WorkspaceShell(
      child: RememberChatLocation(
        location: Paths.app,
        child: EmptyChatScreen(
          projectId: projectId,
          projectName: project?.name,
          resources: composerResourceSlot(ref),
        ),
      ),
    );
  }
}
