import 'package:bossip_mobile/features/chat/api/mention_api.dart';
import 'package:bossip_mobile/features/skills/utils/group_skills.dart';
import 'package:bossip_mobile/shared/models/skill.dart';
import 'package:flutter_test/flutter_test.dart';

/// unified_skill_registry: a built-in keeps the name, and the replaced
/// package arrives as a row of its own with `shadowed_by`
/// (backend `skill/precedence.py`). The Skill page showed two rows with one
/// name and no hint which was inactive, and the mention list named both.
InstalledSkill skill(
  String name, {
  String? installDir,
  String source = 'container',
  String? shadowedBy,
}) => InstalledSkill.fromJson({
  'name': name,
  'install_dir': ?installDir,
  'source': source,
  'description': '$name desc',
  'shadowed_by': ?shadowedBy,
});

void main() {
  test('a replaced package is its own group, marked, and still removable', () {
    final groups = groupSkills([
      skill('docx', source: 'project'),
      skill('docx', installDir: 'docx', shadowedBy: 'builtin'),
    ]);
    expect(groups, hasLength(2));
    final active = groups.first;
    final replaced = groups.last;
    expect(active.origin, 'host');
    expect(active.shadowedBy, isNull);
    expect(replaced.shadowedBy, 'builtin');
    expect(replaced.isPack, isFalse);
    expect(replaced.removable, isTrue);
    expect(replaced.id, 'docx');
    // Same id, distinct keys for the expansion state.
    expect(active.id, replaced.id);
    expect({for (final g in groups) g.key}, hasLength(2));
  });

  test('only the replaced member of a pack is marked', () {
    final groups = groupSkills([
      skill('docx', source: 'project'),
      skill('pdf', installDir: 'anthropic-skills'),
      skill('docx', installDir: 'anthropic-skills', shadowedBy: 'builtin'),
    ]);
    final pack = groups.firstWhere((g) => g.isPack);
    expect(pack.members.map((m) => m.name), ['pdf', 'docx']);
    expect(pack.shadowedBy, isNull);
    expect(pack.shadowedMembers, ['docx']);
  });

  test('a group without an install directory keeps its name as the id', () {
    final groups = groupSkills([skill('scheduled-tasks', source: 'project')]);
    expect(groups.single.id, 'scheduled-tasks');
    expect(groups.single.key, isNot(isEmpty));
  });

  test('the mention list drops a replaced package', () {
    final entries = parseMentionEntries([
      {'name': 'docx', 'description': 'built-in'},
      {
        'name': 'docx',
        'description': 'installed copy',
        'shadowed_by': 'builtin',
      },
      {'name': 'pdf', 'model_invocable': false},
      {'name': 'background', 'user_invocable': false},
    ]);
    expect(entries.map((e) => e.description ?? e.name), ['built-in', 'pdf']);
  });
}
