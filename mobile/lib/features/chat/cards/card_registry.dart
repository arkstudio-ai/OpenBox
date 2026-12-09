import 'package:flutter/material.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/models/json.dart';
import '../widgets/markdown_view.dart';
import 'approval_card.dart';
import 'server_card.dart';

/// Per-kind extras for a server card. A kind without an entry still pops up
/// and answers: the sheet shows its question and option labels as they are.
/// Adding a card kind means registering it on the backend
/// (`question/cards.py`) and, only if it needs more than labels, here.
class CardRenderer {
  const CardRenderer({
    this.optionDetail,
    this.cardDetail,
    this.plainQuestion = false,
  });

  /// Extra line(s) under one option's label and description.
  final Widget? Function(BuildContext context, ServerCardOption option)?
  optionDetail;

  /// What the whole card is about, under its question: in the popup sheet and
  /// in the question card that stays in the conversation (`QuestionDock`).
  final Widget? Function(BuildContext context, ServerCard card)? cardDetail;

  /// Show the question as plain text, not Markdown ([CardQuestion]).
  final bool plainQuestion;
}

final Map<String, CardRenderer> cardRenderers = {
  // backend tool/video_model_card.py
  'video_model_switch': CardRenderer(optionDetail: _videoOptionDetail),
  // A tool call waiting for approval (docs/plans/durable-approvals.md). Its
  // question quotes the call's targets, which the model wrote (a command, a
  // path): plain text, so it cannot render as a link or an image.
  'approval': CardRenderer(cardDetail: approvalCardDetail, plainQuestion: true),
};

/// A card's question as its [kind] shows it: Markdown, or plain text for a
/// kind registered with [CardRenderer.plainQuestion].
class CardQuestion extends StatelessWidget {
  const CardQuestion(this.question, {super.key, this.kind});

  final String question;
  final String? kind;

  @override
  Widget build(BuildContext context) {
    if (cardRenderers[kind]?.plainQuestion != true) {
      return MarkdownView(question);
    }
    final t = context.tokens;
    return Text(
      question,
      key: const Key('card-question-plain'),
      style: TextStyle(fontSize: FontSizes.lg, height: 1.78, color: t.ink),
    );
  }
}

Widget? _videoOptionDetail(BuildContext context, ServerCardOption option) {
  final video = option.extra['video'];
  if (video is! Map<String, dynamic>) return null;
  final description = asString(video['description']) ?? '';
  // The option's own description is the price; the tier says what it is for.
  if (description.isEmpty || description == option.description) return null;
  final t = context.tokens;
  return Text(
    description,
    style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
  );
}
