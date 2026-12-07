import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../features/billing/widgets/credit_status.dart';
import '../features/chat/api/assistant_api.dart';
import '../features/chat/state/assistant_overview.dart';
import '../features/cron/widgets/cron_status_pill.dart';
import '../features/onboarding/state/onboarding_store.dart';
import '../features/onboarding/widgets/coach_mark.dart';
import '../features/workspace/state/workspace_store.dart';
import '../features/workspace/widgets/session_drawer.dart';
import '../shared/api/ui_mode_store.dart';
import '../shared/appearance/tokens.dart';
import '../shared/appearance/type_scale.dart';
import '../shared/events/bus.dart';
import '../shared/i18n/i18n.dart';
import '../shared/router/paths.dart';

/// The workspace shell (web `WorkspaceLayout` + `Topbar`), mobile re-flow:
/// the sidebar becomes a drawer, the right panel a routed screen. Hosts the
/// route-specific navigation; WorkspaceBootstrap owns the shared connection.
class WorkspaceShell extends ConsumerStatefulWidget {
  const WorkspaceShell({
    super.key,
    this.sessionId,
    required this.child,
    this.title,
    this.actions = const [],
    this.returnToProduction = false,
  });

  final String? sessionId;
  final Widget child;
  final String? title;
  final bool returnToProduction;

  /// Page-specific entries at the end of the top bar (web `Topbar` actions),
  /// such as the personal assistant's "我的任务".
  final List<Widget> actions;

  @override
  ConsumerState<WorkspaceShell> createState() => _WorkspaceShellState();
}

class _WorkspaceShellState extends ConsumerState<WorkspaceShell> {
  StreamSubscription<AppEvent>? _workbenchSub;
  final _scaffoldKey = GlobalKey<ScaffoldState>();

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addPostFrameCallback((_) {
      ref.read(onboardingProvider.notifier).ensureLoaded();
      if (widget.sessionId != null && !widget.returnToProduction) {
        unawaited(_panelEntryGuide());
      }
      // Cross-feature: chat "审阅 →" emits workbench.open (web D.6).
      _workbenchSub = ref.read(appEventBusProvider).on('workbench.open').listen(
        (event) {
          final sessionId = event.payload['sessionId'];
          final kind = event.payload['kind'];
          if (sessionId is String && mounted) {
            context.push(
              Paths.workbench(
                sessionId,
                tab: kind is String && kind.isNotEmpty ? kind : 'review',
                control: kind == 'desktop' && event.payload['control'] == true,
              ),
            );
          } else if (kind == 'desktop' && mounted) {
            context.push(Paths.desktop);
          }
        },
      );
    });
  }

  @override
  void dispose() {
    unawaited(_workbenchSub?.cancel());
    super.dispose();
  }

  // In the drawer's order, top to bottom: the centre pages are tiles (a
  // rounded square frames each, Radii.md), the projects fill the rest.
  static const _drawerMarks = [
    ('drawer.desktop', 'desktop', 10.0),
    ('drawer.inbox', 'inbox', 10.0),
    ('drawer.cron', 'cron', 10.0),
    ('drawer.resources', 'resources', 10.0),
    ('drawer.skills', 'skills', 10.0),
    ('drawer.authCenter', 'authCenter', 10.0),
    ('drawer.billing', 'billing', 10.0),
    ('drawer.projects', 'projects', 14.0),
  ];

  /// L3 sidebar walkthrough on the account's first drawer open.
  Future<void> _drawerGuide() async {
    final onboarding = ref.read(onboardingProvider.notifier);
    await onboarding.whenLoaded();
    if (!mounted) return;
    if (!onboarding.shouldShow(Guides.drawer)) {
      await _creditsGuide();
      return;
    }
    final i18n = ref.read(i18nProvider);
    await showCoachMarks(
      context,
      ref,
      guideKey: Guides.drawer,
      steps: [
        for (final (anchor, key, radius) in _drawerMarks)
          CoachStep(
            anchor: anchor,
            title: i18n.t('onboarding:marks.drawer.$key.title'),
            body: i18n.t('onboarding:marks.drawer.$key.body'),
            radius: radius,
          ),
      ],
    );
    if (mounted) await _creditsGuide();
  }

  /// M2: the credits line gets its own bubble once the sidebar tour is done.
  Future<void> _creditsGuide() async {
    final onboarding = ref.read(onboardingProvider.notifier);
    if (!mounted || !onboarding.shouldShow(Guides.credits)) return;
    final i18n = ref.read(i18nProvider);
    await showCoachMarks(
      context,
      ref,
      guideKey: Guides.credits,
      steps: [
        CoachStep(
          anchor: 'drawer.credits',
          title: i18n.t('onboarding:m2.credits.title'),
          body: i18n.t('onboarding:m2.credits.body'),
          radius: 6,
          padding: 6,
        ),
      ],
    );
  }

  /// L3 panel entry bubble on the first conversation screen.
  Future<void> _panelEntryGuide() async {
    final onboarding = ref.read(onboardingProvider.notifier);
    await onboarding.whenLoaded();
    if (!mounted || !onboarding.shouldShow(Guides.panelEntry)) return;
    await ref.read(guideQueueProvider.notifier).whenIdle();
    if (!mounted) return;
    final i18n = ref.read(i18nProvider);
    await showCoachMarks(
      context,
      ref,
      guideKey: Guides.panelEntry,
      steps: [
        CoachStep(
          anchor: 'panel.entry',
          title: i18n.t('onboarding:marks.panelEntry.title'),
          body: i18n.t('onboarding:marks.panelEntry.body'),
        ),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final assistantScope = ref.watch(assistantScopeProvider);
    final assistantUnread = assistantScope == null
        ? 0
        : ref
                  .watch(assistantOverviewProvider(assistantScope))
                  .valueOrNull
                  ?.unreadCount ??
              0;
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final light = ref.watch(uiModeProvider.select((s) => s.isLight));
    final workspace = ref.watch(workspaceProvider).valueOrNull;
    final session = widget.sessionId == null
        ? null
        : workspace?.sessionById(widget.sessionId!);
    final project = workspace?.projectById(session?.projectId);

    final title =
        widget.title ??
        (widget.sessionId == null
            ? 'bossip'
            : (session?.title.isNotEmpty ?? false)
            ? session!.title
            : i18n.t('workspace:untitledChat'));
    final subtitle = widget.sessionId == null
        ? null
        : project?.name ?? i18n.t('workspace:unsorted');

    return PopScope<Object?>(
      // Includes the drawer's local history entry. Pushed chat pages keep
      // their normal pop (and iOS swipe); only a root chat opens the menu.
      canPop: ModalRoute.canPopOf(context) ?? false,
      onPopInvokedWithResult: (didPop, _) {
        if (didPop || ModalRoute.of(context)?.isCurrent != true) return;
        if (MediaQuery.viewInsetsOf(context).bottom > 0) {
          FocusManager.instance.primaryFocus?.unfocus();
          return;
        }
        // Light 模式 has no drawer to speak of: `LightHomeAnchor` takes a
        // root chat back to the Light home.
        if (light) return;
        _scaffoldKey.currentState?.openDrawer();
      },
      child: Scaffold(
        key: _scaffoldKey,
        backgroundColor: t.bg,
        appBar: AppBar(
          titleSpacing: 0,
          // Light 模式 reaches a chat from its tabs, so the corner leads back
          // there; the drawer is the pro workspace's way around.
          leading: light
              ? BackButton(
                  key: const Key('light-chat-back'),
                  onPressed: () => Navigator.maybePop(context),
                )
              : null,
          title: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                title,
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(
                  fontSize: FontSizes.lg,
                  fontWeight: FontWeight.w500,
                  color: t.ink,
                ),
              ),
              if (subtitle != null)
                Text(
                  subtitle,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                ),
            ],
          ),
          actions: [
            if (widget.returnToProduction && widget.sessionId != null)
              TextButton(
                key: const Key('production-return'),
                onPressed: () => context.canPop()
                    ? context.pop()
                    : context.go(Paths.lightProduction(widget.sessionId!)),
                child: Text(i18n.t('light:production.returnToProduction')),
              ),
            // Cron reminder pill before the panel toggle (web Topbar).
            if (widget.sessionId != null && !widget.returnToProduction)
              CronStatusPill(
                projectId: session?.projectId,
                onOpen: () => context.push(
                  Paths.workbench(widget.sessionId!, tab: 'cron'),
                ),
              ),
            if (widget.sessionId != null && !widget.returnToProduction)
              CoachAnchor(
                name: 'panel.entry',
                child: IconButton(
                  icon: Icon(
                    Icons.space_dashboard_outlined,
                    size: 20,
                    color: t.n700,
                  ),
                  tooltip: i18n.t('workspace:openPanel'),
                  onPressed: () =>
                      context.push(Paths.workbench(widget.sessionId!)),
                ),
              ),
            ...widget.actions,
            const SizedBox(width: 4),
          ],
        ),
        drawer: light
            ? null
            : SessionDrawer(
                activeSessionId: widget.sessionId,
                assistantUnread: assistantUnread,
              ),
        onDrawerChanged: (isOpen) {
          // The drawer overlays the entire screen. A chat composer keyboard
          // must not cover its account/settings actions (including swipe-open).
          if (isOpen) FocusManager.instance.primaryFocus?.unfocus();
          if (isOpen) {
            WidgetsBinding.instance.addPostFrameCallback(
              (_) => unawaited(_drawerGuide()),
            );
          }
        },
        body: Column(
          children: [
            const WorkspaceCreditStatus(),
            Expanded(child: widget.child),
          ],
        ),
      ),
    );
  }
}
