import '../../../shared/models/json.dart';

/// One merchant store per workspace (docs/plans/OPS_CASE_PLAN.md §3.1). The Light
/// home reads its name; the backend reads the rest.
class Store {
  const Store({required this.id, required this.name, this.headline});

  factory Store.fromJson(Map<String, dynamic> json) => Store(
    id: asString(json['id']) ?? '',
    name: asString(json['name']) ?? '',
    headline: asString(json['headline']),
  );

  final String id;
  final String name;

  /// What the shop leads with (主打).
  final String? headline;
}
