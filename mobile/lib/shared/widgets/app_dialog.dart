import 'package:flutter/material.dart';

import '../appearance/tokens.dart';

/// App dialogs share one header, scrollable content, and a fixed action area.
/// Sheets are for choosing or editing. Centered dialogs confirm an action.
class AppDialogFrame extends StatelessWidget {
  const AppDialogFrame({
    super.key,
    required this.title,
    required this.body,
    this.actions = const [],
    this.beforeActions,
    this.sheet = false,
    this.scrollBody = true,
    this.closeKey,
  });

  final String title;
  final Widget body;
  final List<Widget> actions;
  final Widget? beforeActions;
  final bool sheet;
  final bool scrollBody;
  final Key? closeKey;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return SafeArea(
      top: false,
      child: Padding(
        padding: EdgeInsets.fromLTRB(
          16,
          sheet ? 4 : 10,
          16,
          12 + (sheet ? MediaQuery.viewInsetsOf(context).bottom : 0),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                Expanded(
                  child: Semantics(
                    header: true,
                    child: Text(
                      title,
                      style: TextStyle(
                        color: t.ink,
                        fontSize: 18,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                  ),
                ),
                IconButton(
                  key: closeKey,
                  tooltip: MaterialLocalizations.of(context).closeButtonTooltip,
                  onPressed: () => Navigator.pop(context),
                  icon: const Icon(Icons.close, size: 20),
                ),
              ],
            ),
            Flexible(
              child: scrollBody ? SingleChildScrollView(child: body) : body,
            ),
            if (beforeActions case final widget?) ...[
              const SizedBox(height: 8),
              widget,
            ],
            if (actions.isNotEmpty) ...[
              const SizedBox(height: 12),
              OverflowBar(
                alignment: MainAxisAlignment.end,
                spacing: 8,
                overflowSpacing: 6,
                children: actions,
              ),
            ],
          ],
        ),
      ),
    );
  }
}

Future<T?> showAppDialog<T>(BuildContext context, WidgetBuilder builder) =>
    showDialog<T>(
      context: context,
      builder: (dialog) => Dialog(
        backgroundColor: dialog.tokens.card,
        insetPadding: const EdgeInsets.symmetric(horizontal: 22, vertical: 24),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18)),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 420),
          child: builder(dialog),
        ),
      ),
    );

Future<T?> showAppSheet<T>(BuildContext context, WidgetBuilder builder) =>
    showModalBottomSheet<T>(
      context: context,
      backgroundColor: context.tokens.card,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
      ),
      constraints: BoxConstraints(
        maxHeight: MediaQuery.sizeOf(context).height * 0.92,
      ),
      builder: builder,
    );

Future<bool> confirmAppAction(
  BuildContext context, {
  required String title,
  required Widget body,
  required String cancel,
  required String confirm,
  bool destructive = false,
  Key? confirmKey,
}) async =>
    await showAppDialog<bool>(
      context,
      (dialog) => AppDialogFrame(
        title: title,
        body: body,
        actions: [
          OutlinedButton(
            onPressed: () => Navigator.pop(dialog, false),
            child: Text(cancel),
          ),
          FilledButton(
            key: confirmKey,
            style: destructive
                ? FilledButton.styleFrom(
                    backgroundColor: dialog.tokens.dangerInk,
                    foregroundColor: dialog.tokens.card,
                  )
                : null,
            onPressed: () => Navigator.pop(dialog, true),
            child: Text(confirm),
          ),
        ],
      ),
    ) ??
    false;
