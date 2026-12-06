/// One request's reasoning field. Dart has no `undefined`, so the whole
/// object stands in for it: a null [Variant] omits the field — which keeps
/// whatever the conversation already stores — while a [Variant] carrying a
/// null [level] is the explicit null that returns the model to its own
/// advertised default.
class Variant {
  const Variant(this.level);

  /// Explicit null: back to this model's advertised default.
  static const modelDefault = Variant(null);

  final String? level;

  @override
  bool operator ==(Object other) => other is Variant && other.level == level;

  @override
  int get hashCode => level.hashCode;
}
