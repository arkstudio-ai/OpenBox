import 'dart:math' as math;

import 'package:flutter/material.dart';

/// Gives the footer the height it needs while keeping the transcript reachable
/// when the keyboard or large text leaves little room.
class ChatComposerLayout extends StatelessWidget {
  const ChatComposerLayout({
    super.key,
    required this.history,
    required this.composer,
    this.header,
    this.notices = const [],
  });

  final Widget history;
  final Widget composer;
  final Widget? header;
  final List<Widget> notices;

  @override
  Widget build(BuildContext context) => Column(
    children: [
      ?header,
      Expanded(
        child: LayoutBuilder(
          builder: (context, viewport) {
            final historySpace = math.min(
              kMinInteractiveDimension,
              viewport.maxHeight / 2,
            );
            return Column(
              children: [
                Expanded(child: history),
                ConstrainedBox(
                  constraints: BoxConstraints(
                    maxHeight: viewport.maxHeight - historySpace,
                  ),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      ...notices,
                      Flexible(child: composer),
                    ],
                  ),
                ),
              ],
            );
          },
        ),
      ),
    ],
  );
}
