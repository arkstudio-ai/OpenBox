import 'package:flutter/material.dart';

import '../../shared/appearance/tokens.dart';
import '../../shared/appearance/type_scale.dart';

/// Hosts the assistant pane supplied by the app, including voice and tasks.
class LightAssistantTab extends StatelessWidget {
  const LightAssistantTab({
    super.key,
    required this.title,
    required this.assistant,
    this.actions = const [],
  });

  final String title;
  final Widget assistant;
  final List<Widget> actions;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return Scaffold(
      backgroundColor: t.bg,
      appBar: AppBar(
        automaticallyImplyLeading: false,
        titleSpacing: 16,
        title: Text(
          title,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: TextStyle(
            fontSize: FontSizes.lg,
            fontWeight: FontWeight.w500,
            color: t.ink,
          ),
        ),
        actions: [...actions, const SizedBox(width: 4)],
      ),
      body: assistant,
    );
  }
}
