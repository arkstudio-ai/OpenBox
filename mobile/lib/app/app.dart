import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_localizations/flutter_localizations.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../features/app_update/android_update.dart';
import '../features/chat/cards/card_popup_host.dart';
import '../features/chat/widgets/composer/resource_slot.dart';
import '../features/voice/widgets/voice_call_host.dart';
import '../shared/appearance/appearance_store.dart';
import '../shared/appearance/theme_builder.dart';
import '../shared/appearance/type_scale.dart';
import '../shared/i18n/device_timezone.dart';
import '../shared/i18n/i18n.dart';
import '../shared/widgets/toast.dart';
import 'device_preferences.dart';
import 'home_anchor.dart';
import 'notification_host.dart';
import 'router.dart';
import 'workspace_bootstrap.dart';

/// Root widget: wires appearance (theme × mode × font-scale) and i18n into
/// MaterialApp.router, floats the toast host above every screen, and puts
/// the voice call bar on top of them all while a call is collapsed.
class BossipApp extends ConsumerStatefulWidget {
  const BossipApp({super.key});

  @override
  ConsumerState<BossipApp> createState() => _BossipAppState();
}

class _BossipAppState extends ConsumerState<BossipApp>
    with WidgetsBindingObserver {
  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted &&
          WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed) {
        _checkAndroidUpdate();
      }
    });
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeLocales(List<Locale>? locales) {
    ref.read(i18nProvider.notifier).refreshSystemLanguage();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      ref.read(i18nProvider.notifier).refreshSystemLanguage();
      ref.invalidate(deviceTimezoneProvider);
      _checkAndroidUpdate();
    }
  }

  void _checkAndroidUpdate() {
    if (hasAndroidUpdates) {
      unawaited(ref.read(androidUpdateProvider.notifier).check());
    }
  }

  @override
  Widget build(BuildContext context) {
    ref.watch(devicePreferencesProvider);
    final appearance = ref.watch(appearanceProvider);
    final i18n = ref.watch(i18nProvider);
    final router = ref.watch(routerProvider);

    return MaterialApp.router(
      title: 'bossip',
      debugShowCheckedModeBanner: false,
      routerConfig: router,
      onNavigationNotification: (notification) =>
          reportFrameworkBack(router, notification),
      theme: buildBossipTheme(appearance.theme, Brightness.light),
      darkTheme: buildBossipTheme(appearance.theme, Brightness.dark),
      themeMode: switch (appearance.mode) {
        ColorMode.light => ThemeMode.light,
        ColorMode.dark => ThemeMode.dark,
        ColorMode.system => ThemeMode.system,
      },
      locale: i18n.locale,
      supportedLocales: const [
        Locale('zh', 'CN'),
        Locale('en', 'US'),
        Locale('vi', 'VN'),
      ],
      localizationsDelegates: const [
        GlobalMaterialLocalizations.delegate,
        GlobalWidgetsLocalizations.delegate,
        GlobalCupertinoLocalizations.delegate,
      ],
      builder: (context, child) {
        // Global UI scale (web html[data-fs] root-font percentages).
        final media = MediaQuery.of(context);
        return MediaQuery(
          data: media.copyWith(
            textScaler: TextScaler.linear(appearance.fontSize.scale),
          ),
          // Tap on any empty area dismisses the keyboard — interactive
          // widgets win the gesture arena, so buttons/fields are unaffected.
          child: ComposerResources(
            slot: composerResourceSlot(ref),
            child: NotificationHost(
              child: WorkspaceBootstrap(
                child: GestureDetector(
                  behavior: HitTestBehavior.translucent,
                  onTap: () {
                    final focus = FocusManager.instance.primaryFocus;
                    if (focus != null && focus.context != null) focus.unfocus();
                  },
                  // The call bar pushes every screen — and the toasts — down.
                  // Server cards pop up over the call sheet too.
                  child: CardPopupHost(
                    child: VoiceCallHost(
                      child: Stack(children: [?child, const ToastHost()]),
                    ),
                  ),
                ),
              ),
            ),
          ),
        );
      },
    );
  }
}
