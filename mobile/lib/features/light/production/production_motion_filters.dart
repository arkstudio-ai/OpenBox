import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/i18n/i18n.dart';
import '../../../shared/widgets/app_dialog.dart';
import '../api/light_api.dart';

Future<MotionTemplateFilters?> showMotionTemplateFilters(
  BuildContext context,
  MotionTemplateFilters filters,
) => showAppSheet<MotionTemplateFilters>(
  context,
  (_) => _MotionFilterSheet(filters: filters),
);

class _MotionFilterSheet extends ConsumerStatefulWidget {
  const _MotionFilterSheet({required this.filters});

  final MotionTemplateFilters filters;

  @override
  ConsumerState<_MotionFilterSheet> createState() => _MotionFilterSheetState();
}

class _MotionFilterSheetState extends ConsumerState<_MotionFilterSheet> {
  late bool _onlyMotion = widget.filters.onlyMotion;
  late String? _aspectRatio = widget.filters.aspectRatio;
  late int? _durationSec = widget.filters.durationSec;
  late bool? _hasDialogue = widget.filters.hasDialogue;
  late String? _heroImage = widget.filters.heroImage;
  late String? _productImage = widget.filters.productImage;
  late String? _handheldShape = widget.filters.handheldShape;
  late final _tags = TextEditingController(text: widget.filters.tags ?? '');
  bool _invalidTags = false;

  String _t(String key, {Map<String, Object?>? vars}) => ref
      .watch(i18nProvider)
      .t('light:production.examples.motionFilters.$key', vars: vars);

  @override
  void dispose() {
    _tags.dispose();
    super.dispose();
  }

  void _apply() {
    if (!_onlyMotion) {
      Navigator.pop(context, unfilteredMotionTemplates);
      return;
    }
    final tags = _tags.text
        .split(RegExp('[,，、]'))
        .map((tag) => tag.trim())
        .where((tag) => tag.isNotEmpty)
        .toSet();
    if (tags.length > 16 || tags.any((tag) => tag.runes.length > 32)) {
      setState(() => _invalidTags = true);
      return;
    }
    final filters = (
      onlyMotion: true,
      aspectRatio: _aspectRatio,
      durationSec: _durationSec,
      hasDialogue: _hasDialogue,
      heroImage: _heroImage,
      productImage: _productImage,
      handheldShape: _handheldShape,
      tags: tags.isEmpty ? null : tags.join(','),
    );
    Navigator.pop(context, filters);
  }

  Widget _field<T>(
    String name,
    T? value,
    Map<T, String> labels,
    ValueChanged<T?> onChanged,
  ) => DropdownButtonFormField<T>(
    key: Key('motion-filter-$name'),
    initialValue: value,
    isExpanded: true,
    decoration: InputDecoration(labelText: _t(name)),
    items: [
      DropdownMenuItem(child: Text(_t('any'))),
      for (final option in labels.entries)
        DropdownMenuItem(value: option.key, child: Text(option.value)),
    ],
    onChanged: onChanged,
  );

  @override
  Widget build(BuildContext context) {
    final imageNeeds = {'optional': _t('optional'), 'required': _t('required')};
    return AppDialogFrame(
      sheet: true,
      title: _t('title'),
      body: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          SwitchListTile(
            key: const Key('motion-filter-mode'),
            contentPadding: EdgeInsets.zero,
            title: Text(_t('onlyMotion')),
            value: _onlyMotion,
            onChanged: (value) => setState(() => _onlyMotion = value),
          ),
          if (_onlyMotion) ...[
            _field('aspectRatio', _aspectRatio, {
              for (final ratio in ['9:16', '16:9', '1:1', '3:4', '4:3', '21:9'])
                ratio: ratio,
            }, (value) => _aspectRatio = value),
            _field('duration', _durationSec, {
              for (final seconds in [
                for (var legacy = 4; legacy <= 15; legacy++) legacy,
                30,
                45,
                60,
              ])
                seconds: _t('seconds', vars: {'seconds': seconds}),
            }, (value) => _durationSec = value),
            _field('dialogue', _hasDialogue, {
              true: _t('hasDialogue'),
              false: _t('noDialogue'),
            }, (value) => _hasDialogue = value),
            _field(
              'heroImage',
              _heroImage,
              imageNeeds,
              (value) => _heroImage = value,
            ),
            _field(
              'productImage',
              _productImage,
              imageNeeds,
              (value) => _productImage = value,
            ),
            _field('handheldShape', _handheldShape, {
              for (final shape in ['none', 'compact', 'long', 'wide', 'other'])
                shape: _t('shapes.$shape'),
            }, (value) => _handheldShape = value),
            TextField(
              key: const Key('motion-filter-tags'),
              controller: _tags,
              decoration: InputDecoration(
                labelText: _t('tags'),
                hintText: _t('tagsHint'),
                errorText: _invalidTags ? _t('tagsError') : null,
              ),
              onChanged: (_) {
                if (_invalidTags) setState(() => _invalidTags = false);
              },
            ),
          ],
        ],
      ),
      actions: [
        TextButton(
          key: const Key('motion-filter-clear'),
          onPressed: () => Navigator.pop(context, unfilteredMotionTemplates),
          child: Text(_t('reset')),
        ),
        FilledButton(
          key: const Key('motion-filter-apply'),
          onPressed: _apply,
          child: Text(_t('apply')),
        ),
      ],
    );
  }
}
