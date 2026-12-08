import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../shared/i18n/i18n.dart';
import '../../shared/widgets/toast.dart';
import '../onboarding/state/onboarding_store.dart';
import '../voice/state/voice_call_controller.dart';
import 'android_update.dart';

/// Mounted only on entry screens so a late response cannot cover an editor.
class AndroidUpdatePrompt extends ConsumerWidget {
  const AndroidUpdatePrompt({
    super.key,
    this.enabled = true,
    required this.child,
  });

  final bool enabled;
  final Widget child;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    if (!hasAndroidUpdates || !enabled) return child;
    final release = ref.watch(androidUpdateProvider);
    final current = ModalRoute.isCurrentOf(context) == true;
    final keyboard = MediaQuery.viewInsetsOf(context).bottom > 0;
    final guide = ref.watch(guideQueueProvider);
    final calling = ref.watch(
      voiceCallControllerProvider.select((call) => call.active),
    );
    if (release != null && current && !keyboard && guide == null && !calling) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!context.mounted ||
            WidgetsBinding.instance.lifecycleState !=
                AppLifecycleState.resumed ||
            ModalRoute.of(context)?.isCurrent != true ||
            ModalRoute.of(context)?.willHandlePopInternally == true ||
            MediaQuery.viewInsetsOf(context).bottom > 0 ||
            ref.read(guideQueueProvider) != null ||
            ref.read(voiceCallControllerProvider).active) {
          return;
        }
        if (ref.read(androidUpdateProvider.notifier).takePrompt(release)) {
          unawaited(_showRelease(context, ref, release));
        }
      });
    }
    return child;
  }
}

class AndroidUpdateCheckTile extends ConsumerStatefulWidget {
  const AndroidUpdateCheckTile({super.key});

  @override
  ConsumerState<AndroidUpdateCheckTile> createState() =>
      _AndroidUpdateCheckTileState();
}

class _AndroidUpdateCheckTileState
    extends ConsumerState<AndroidUpdateCheckTile> {
  bool _checking = false;

  Future<void> _check() async {
    if (_checking) return;
    final i18n = ref.read(i18nProvider);
    setState(() => _checking = true);
    try {
      final release = await ref
          .read(androidUpdateProvider.notifier)
          .check(manual: true);
      if (!mounted || ModalRoute.of(context)?.isCurrent != true) return;
      if (release == null) {
        ref.read(toastProvider.notifier).info(i18n.t('app_update:upToDate'));
      } else {
        await _showRelease(context, ref, release);
      }
    } on Exception {
      if (mounted) {
        ref
            .read(toastProvider.notifier)
            .error(i18n.t('app_update:checkFailed'));
      }
    } finally {
      if (mounted) setState(() => _checking = false);
    }
  }

  @override
  Widget build(BuildContext context) => ListTile(
    leading: const Icon(Icons.system_update_outlined),
    title: Text(ref.watch(i18nProvider).t('app_update:check')),
    trailing: _checking
        ? const SizedBox.square(
            dimension: 18,
            child: CircularProgressIndicator(strokeWidth: 2),
          )
        : null,
    onTap: _checking ? null : _check,
  );
}

Future<void> _showRelease(
  BuildContext context,
  WidgetRef ref,
  AndroidRelease release,
) async {
  final i18n = ref.read(i18nProvider);
  final updates = ref.read(androidUpdateProvider.notifier);
  final toast = ref.read(toastProvider.notifier);
  final download = await showDialog<bool>(
    context: context,
    builder: (dialog) => AlertDialog(
      title: Text(i18n.t('app_update:title')),
      content: Text(
        i18n.t('app_update:body', vars: {'version': release.version}),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(dialog, false),
          child: Text(i18n.t('app_update:later')),
        ),
        FilledButton(
          onPressed: () => Navigator.pop(dialog, true),
          child: Text(i18n.t('app_update:download')),
        ),
      ],
    ),
  );
  // SharedPreferences updates its in-memory value before the platform write.
  // A failed write should not stop the visitor from reaching the download.
  unawaited(updates.defer(release).onError<Exception>((_, _) {}));
  if (download != true) return;
  try {
    if (await launchUrl(
      androidDownloadPage,
      mode: LaunchMode.externalApplication,
    )) {
      return;
    }
  } on Exception {
    // No activity accepted the URL. The manual check can try again.
  }
  if (context.mounted) toast.error(i18n.t('app_update:openFailed'));
}
