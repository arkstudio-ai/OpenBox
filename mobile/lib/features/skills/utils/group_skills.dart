/// Grouping installed skills back into the things that were actually
/// installed — a 1:1 port of frontend-v2
/// `features/skills-center/lib/group-skills.ts`.
///
/// A skill pack is one install that unpacks into many skills: cloning
/// anthropic/skills lands 19 SKILL.md files under one directory, and the scan
/// reports 19 entries that all carry the same install_dir. Listing them flat
/// makes 我的 read as 23 installs when the person performed four, and — worse
/// — the uninstall on any one row is addressed by install_dir, so removing
/// docx would take the other 18 with it without saying so.
///
/// A built-in Skill can also keep a name an installed package uses
/// (`shadowed_by`, backend switch `unified_skill_registry`): the listing then
/// carries the built-in and, on a row of its own, the replaced package. The
/// two never share a group, and the package says that it is the inactive one.
library;

import '../../../shared/models/skill.dart';

class SkillGroup {
  const SkillGroup({
    required this.id,
    String? key,
    required this.name,
    required this.members,
    required this.isPack,
    required this.removable,
    required this.origin,
    required this.category,
    required this.publicationStatus,
    this.libraryId,
    this.catalogId,
    this.publishedAt,
    this.listing,
    this.listingNote,
    this.isOfficial = false,
    this.shadowedBy,
    this.shadowedMembers = const [],
    this.icon,
    this.description,
  }) : key = key ?? id;

  /// The directory the install produced — what uninstall actually removes.
  final String id;

  /// Unique among the groups (expansion state, list keys): [id] repeats when
  /// a built-in keeps the name of an installed package.
  final String key;

  /// Shown as the row title.
  final String name;
  final List<InstalledSkill> members;

  /// A pack is anything one install left behind as more than one skill.
  final bool isPack;

  /// Only container installs can be removed from here.
  final bool removable;

  /// Where it came from — decides which badge the row wears.
  final String origin; // container | builtin | host

  /// Product grouping supplied by the backend's durable install registry.
  final String category; // personal | store | installed | builtin | host
  final String? publicationStatus; // unpublished | published
  final String? libraryId;
  final String? catalogId;
  final String? publishedAt;

  /// The operator's half of a personal package's story: where its release
  /// stands on the shelf. See `utils/listing.dart` for why the two axes stay
  /// separate rather than collapsing into one status.
  final String? listing; // pending | listed | rejected | delisted
  final String? listingNote;
  final bool isOfficial;

  /// What replaces this whole install (every member is shadowed): it is inactive.
  final String? shadowedBy;

  /// Members of a pack that a built-in of the same name replaces.
  final List<String> shadowedMembers;
  final String? icon;
  final String? description;

  bool get isPersonal => category == 'personal';

  bool get isPublished => publicationStatus == 'published';
}

String _legacyCategory(InstalledSkill skill) {
  if (skill.source == 'builtin') return 'builtin';
  if (skill.source == 'container') return 'installed';
  return 'host';
}

List<SkillGroup> groupSkills(List<InstalledSkill> skills) {
  final byKey = <String, List<InstalledSkill>>{};
  for (final skill in skills) {
    // Host skills have no install_dir; they are their own group and are not
    // removable anyway. Directories and host names are separate key spaces,
    // so a built-in never joins an installed package that shares its name.
    final key = (skill.installDir?.isNotEmpty ?? false)
        ? 'dir:${skill.installDir!}'
        : 'name:${skill.name}';
    byKey.putIfAbsent(key, () => []).add(skill);
  }

  final groups = <SkillGroup>[];
  for (final entry in byKey.entries) {
    final members = entry.value;
    final isPack = members.length > 1;
    final first = members.first;
    final id = (first.installDir?.isNotEmpty ?? false)
        ? first.installDir!
        : first.name;
    final category = first.category ?? _legacyCategory(first);
    final hasContainer = members.any((m) => m.source == 'container');
    final shadowed = [
      for (final m in members)
        if (m.shadowedBy?.isNotEmpty ?? false) m.name,
    ];
    final allShadowed = shadowed.length == members.length;
    groups.add(
      SkillGroup(
        id: id,
        key: entry.key,
        // A pack is named by its directory, since no single member's name
        // describes the whole thing.
        name: isPack ? id : first.name,
        members: members,
        isPack: isPack,
        removable: hasContainer,
        origin: hasContainer
            ? 'container'
            : members.any((m) => m.source == 'builtin')
            ? 'builtin'
            : 'host',
        category: category,
        publicationStatus: category == 'personal'
            ? (first.publicationStatus ?? 'unpublished')
            : null,
        libraryId: first.libraryId,
        catalogId: first.catalogId,
        publishedAt: first.publishedAt,
        listing: first.listing,
        listingNote: first.listingNote,
        isOfficial: first.isOfficial,
        shadowedBy: allShadowed ? first.shadowedBy : null,
        shadowedMembers: allShadowed ? const [] : shadowed,
        icon: isPack ? null : first.icon,
        description: isPack ? null : first.description,
      ),
    );
  }

  // Packs first, then alphabetical: the biggest thing installed is the one
  // someone is most likely looking for. Of two rows with one name, the active
  // one comes first.
  groups.sort((a, b) {
    if (a.isPack != b.isPack) return a.isPack ? -1 : 1;
    final byName = a.name.compareTo(b.name);
    if (byName != 0) return byName;
    return (a.shadowedBy == null ? 0 : 1) - (b.shadowedBy == null ? 0 : 1);
  });
  return groups;
}

/// One dependency and what has to happen to it (web `Dependency`).
class SkillDependency {
  const SkillDependency({
    required this.name,
    required this.configured,
    this.catalog,
  });

  final String name;

  /// Already configured on the sandbox, just not connected.
  final bool configured;

  /// Present when the store knows how to install it.
  final CatalogEntry? catalog;

  bool get actionable => configured || catalog != null;
}

/// Dependencies of [requiresMcp] that are not usable yet.
///
/// "Configured but disconnected" and "not there at all" both leave the skill
/// broken, but they need different fixes, so they are distinguished rather
/// than lumped into one "missing".
List<SkillDependency> unmetDependencies(
  List<String> requiresMcp,
  List<McpServer> servers,
  List<CatalogEntry> catalogMcp,
) {
  final byName = {for (final s in servers) s.name: s};
  final catalogByName = {for (final c in catalogMcp) c.name: c};
  final out = <SkillDependency>[];
  for (final name in requiresMcp) {
    final server = byName[name];
    if (server != null && server.isConnected) continue;
    out.add(
      SkillDependency(
        name: name,
        configured: server != null,
        catalog: catalogByName[name],
      ),
    );
  }
  return out;
}
