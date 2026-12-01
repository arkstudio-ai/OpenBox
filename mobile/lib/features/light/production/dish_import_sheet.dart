import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/api_error.dart';
import '../../../shared/appearance/tokens.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/utils/error_text.dart';
import '../../../shared/widgets/app_dialog.dart';
import 'production_api.dart';

enum DishImageSource { materials, album, library }

final _namedPrice = RegExp(
  r'^(.+?)\s*[:：,，\t]\s*((?:[¥￥$₫€]|VND|USD|CNY)?\s*\d[\d.,]*(?:\s*(?:元|块|₫|đ|VND|USD|CNY))?(?:\s*[/／]\s*[^\s]+)?)$',
  caseSensitive: false,
);
final _spacedPrice = RegExp(
  r'^(.+?)(?:\s+|(?=[¥￥$₫€]))((?:[¥￥$₫€]\s*)?\d[\d.,]*(?:\s*(?:元|块|₫|đ|VND|USD|CNY))?(?:\s*[/／]\s*[^\s]+)?)$',
  caseSensitive: false,
);
final _markedPrice = RegExp(
  r'^(.+?)(\d[\d.,]*\s*(?:元|块|₫|đ)(?:[/／]\s*[^\s]+)?)$',
);
final _leadingBullet = RegExp(r'^(?:[•·●▪*]|[-–—]+|\d+[、.)）])\s*');
final _dishNameLetter = RegExp(r'\p{L}', unicode: true);
final _standalonePrice = RegExp(
  r'^(?:[¥￥$₫€]|VND|USD|CNY)?\s*\d[\d.,]*\s*(?:元|块|₫|đ|VND|USD|CNY)?(?:\s*[/／]\s*[^\s]+)?$',
  caseSensitive: false,
);

List<ProductionDish> parseDishList(String input) => [
  for (final line in input.split(RegExp(r'[\r\n;；]+')))
    if (line.trim().replaceFirst(_leadingBullet, '') case final value)
      if (_dishNameLetter.hasMatch(value) && !_standalonePrice.hasMatch(value))
        _parseDish(value),
];

ProductionDish _parseDish(String line) {
  final match =
      _namedPrice.firstMatch(line) ??
      _spacedPrice.firstMatch(line) ??
      _markedPrice.firstMatch(line);
  return match == null
      ? ProductionDish(line, '')
      : ProductionDish(match.group(1)!.trim(), match.group(2)!.trim());
}

class _DishRow {
  _DishRow(ProductionDish dish) : name = dish.name, price = dish.price;

  String name;
  String price;
}

class DishImportSheet extends ConsumerStatefulWidget {
  const DishImportSheet({
    super.key,
    required this.existing,
    required this.recognize,
    required this.hasMaterials,
    this.replaceSame,
    this.settings,
    this.modelLabel,
    this.resultLabel,
    this.retry,
    this.showImages = false,
  });

  final List<ProductionDish> existing;
  final Future<ProductionDishRecognition?> Function(DishImageSource) recognize;
  final Future<ProductionDishRecognition?> Function()? retry;
  final bool hasMaterials;
  final bool showImages;
  final bool Function()? replaceSame;
  final Widget Function(VoidCallback refresh)? settings;
  final String Function()? modelLabel;
  final String Function(ProductionDishRecognition)? resultLabel;

  @override
  ConsumerState<DishImportSheet> createState() => _DishImportSheetState();
}

class _DishImportSheetState extends ConsumerState<DishImportSheet> {
  final _text = TextEditingController();
  late bool _images = widget.showImages;
  List<_DishRow>? _rows;
  bool _busy = false;
  bool _allowBlank = false;
  final _selected = <_DishRow>{};
  int _priceRevision = 0;
  Object? _error;
  String? _usedModel;

  bool get _replaceSame => widget.replaceSame?.call() ?? false;

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  String _key(String name) => name.trim().toLowerCase();

  List<ProductionDish> _merge(List<_DishRow> rows) {
    final dishes = [...widget.existing];
    for (final row in rows) {
      final dish = ProductionDish(row.name.trim(), row.price.trim());
      final duplicate = dishes.indexWhere(
        (item) => _key(item.name) == _key(dish.name),
      );
      if (duplicate < 0) {
        dishes.add(dish);
      } else if (_replaceSame) {
        dishes[duplicate] = dish;
      }
    }
    return dishes;
  }

  void _preview(List<ProductionDish> dishes) {
    setState(() {
      _rows = dishes.map(_DishRow.new).toList();
      _allowBlank = false;
      _selected.clear();
      _error = null;
    });
  }

  Future<void> _recognize(DishImageSource? source) async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final result = source == null
          ? await widget.retry?.call()
          : await widget.recognize(source);
      if (mounted && result != null) {
        _usedModel = widget.resultLabel?.call(result);
        _preview(result.dishes);
      }
    } catch (error) {
      if (mounted) setState(() => _error = error);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _batchPrice() async {
    final i18n = ref.read(i18nProvider);
    var price = '';
    final value = await showAppDialog<String>(
      context,
      (dialog) => AppDialogFrame(
        title: i18n.t('light:production.dishBatch.price'),
        body: TextField(
          maxLength: 32,
          autofocus: true,
          decoration: InputDecoration(
            labelText: i18n.t('light:production.dishBatch.amount'),
          ),
          onChanged: (value) => price = value,
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(dialog),
            child: Text(i18n.t('common:action.cancel')),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(dialog, price.trim()),
            child: Text(i18n.t('common:action.confirm')),
          ),
        ],
      ),
    );
    if (value == null || !mounted) return;
    setState(() {
      for (final row in _selected) {
        row.price = value;
      }
      _priceRevision++;
    });
  }

  Future<void> _removeSelected() async {
    final i18n = ref.read(i18nProvider);
    final accepted = await confirmAppAction(
      context,
      title: i18n.t('light:production.dishBatch.removeTitle'),
      body: Text(
        i18n.t(
          'light:production.dishBatch.removeBody',
          vars: {'count': _selected.length},
        ),
      ),
      cancel: i18n.t('common:action.cancel'),
      confirm: i18n.t('light:production.dishBatch.remove'),
      destructive: true,
    );
    if (!mounted || !accepted) return;
    setState(() {
      _rows?.removeWhere(_selected.contains);
      _selected.clear();
    });
  }

  @override
  Widget build(BuildContext context) {
    final i18n = ref.watch(i18nProvider);
    final t = context.tokens;
    String text(String name, {Map<String, Object?>? vars}) =>
        i18n.t('light:production.dishImport.$name', vars: vars);
    final rows = _rows;
    final merged = rows == null ? null : _merge(rows);
    final blank = rows?.any((row) => row.price.trim().isEmpty) ?? false;
    final seen = widget.existing.map((dish) => _key(dish.name)).toSet();
    final duplicates = <_DishRow>{
      if (rows != null)
        for (final row in rows)
          if (!seen.add(_key(row.name))) row,
    };
    final valid =
        rows != null &&
        rows.isNotEmpty &&
        rows.every(
          (row) =>
              row.name.trim().isNotEmpty &&
              row.name.length <= 100 &&
              row.price.length <= 32,
        ) &&
        merged!.length <= 30 &&
        (!blank || _allowBlank);

    return AppDialogFrame(
      sheet: true,
      title: text(rows == null ? 'title' : 'review'),
      beforeActions: rows == null
          ? null
          : widget.settings?.call(() {
              if (mounted) setState(() {});
            }),
      body: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (rows == null) ...[
            SegmentedButton<bool>(
              segments: [
                ButtonSegment(value: false, label: Text(text('text'))),
                ButtonSegment(value: true, label: Text(text('photos'))),
              ],
              selected: {_images},
              onSelectionChanged: _busy
                  ? null
                  : (value) => setState(() => _images = value.first),
            ),
            const SizedBox(height: 12),
            if (!_images) ...[
              TextField(
                key: const Key('dish-import-text'),
                controller: _text,
                minLines: 4,
                maxLines: 7,
                maxLength: 6000,
                onChanged: (_) => setState(() {}),
                decoration: InputDecoration(hintText: text('hint')),
              ),
              OutlinedButton.icon(
                onPressed: () async {
                  final clipboard = await Clipboard.getData(
                    Clipboard.kTextPlain,
                  );
                  final value = clipboard?.text;
                  if (!mounted || value == null) return;
                  _text.text = value.length > 6000
                      ? value.substring(0, 6000)
                      : value;
                  setState(() {});
                },
                icon: const Icon(Icons.content_paste_outlined),
                label: Text(text('paste')),
              ),
            ] else ...[
              if (widget.modelLabel != null)
                Text(
                  '${i18n.t('light:production.settingControls.textTier')} · ${widget.modelLabel!()}',
                ),
              if (widget.settings != null)
                widget.settings!(() {
                  if (mounted) setState(() => _error = null);
                }),
              Text(text('photoHint')),
              if (widget.hasMaterials)
                OutlinedButton(
                  onPressed: _busy
                      ? null
                      : () => _recognize(DishImageSource.materials),
                  child: Text(text('materials')),
                ),
              OutlinedButton(
                onPressed: _busy
                    ? null
                    : () => _recognize(DishImageSource.album),
                child: Text(text('album')),
              ),
              OutlinedButton(
                onPressed: _busy
                    ? null
                    : () => _recognize(DishImageSource.library),
                child: Text(i18n.t('light:production.library')),
              ),
              if (_busy) const LinearProgressIndicator(),
              if (_error != null)
                Text(switch (apiErrorOf(_error!)?.code) {
                  'LIGHT_CHAT_MODEL_VISION_REQUIRED' => text('visionRequired'),
                  'LIGHT_MENU_IMPORT_TIMEOUT' => text('recognitionTimeout'),
                  _ => errorText(i18n, _error!),
                }, style: TextStyle(color: t.dangerInk)),
              if (widget.retry != null &&
                  _error != null &&
                  const {
                    'LIGHT_MENU_IMPORT_TIMEOUT',
                    'LIGHT_MENU_IMPORT_FAILED',
                    'LIGHT_MENU_IMPORT_RUNNING',
                  }.contains(apiErrorOf(_error!)?.code))
                OutlinedButton(
                  onPressed: _busy ? null : () => _recognize(null),
                  child: Text(i18n.t('common:action.retry')),
                ),
            ],
          ] else ...[
            if (_usedModel != null && _images)
              Text(
                '${i18n.t('light:production.settingControls.textTier')} · ${_usedModel!}',
              ),
            Text(
              text(
                rows.isEmpty ? 'empty' : 'count',
                vars: {'count': rows.length},
              ),
            ),
            if (duplicates.isNotEmpty)
              Text(
                i18n.t(
                  'light:production.dishBatch.currentRule',
                  vars: {
                    'rule': i18n.t(
                      _replaceSame
                          ? 'light:production.settingControls.replaceDishes'
                          : 'light:production.settingControls.keepDishes',
                    ),
                  },
                ),
              ),
            if (rows.isNotEmpty)
              Wrap(
                spacing: 6,
                runSpacing: 2,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  Text(
                    i18n.t(
                      'light:production.dishBatch.selected',
                      vars: {'count': _selected.length},
                    ),
                  ),
                  TextButton(
                    key: const Key('dish-select-all'),
                    onPressed: () => setState(() {
                      final all = _selected.length == rows.length;
                      _selected.clear();
                      if (!all) _selected.addAll(rows);
                    }),
                    child: Text(
                      i18n.t(
                        _selected.length == rows.length
                            ? 'light:production.dishBatch.clearAll'
                            : 'light:production.dishBatch.selectAll',
                      ),
                    ),
                  ),
                  TextButton(
                    key: const Key('dish-batch-price'),
                    onPressed: _selected.isEmpty ? null : _batchPrice,
                    child: Text(i18n.t('light:production.dishBatch.price')),
                  ),
                  TextButton(
                    onPressed: _selected.isEmpty ? null : _removeSelected,
                    child: Text(i18n.t('light:production.dishBatch.remove')),
                  ),
                ],
              ),
            for (final row in rows)
              Padding(
                key: ObjectKey(row),
                padding: const EdgeInsets.only(top: 8, bottom: 4),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Checkbox(
                      value: _selected.contains(row),
                      onChanged: (value) => setState(() {
                        if (value == true) {
                          _selected.add(row);
                        } else {
                          _selected.remove(row);
                        }
                      }),
                    ),
                    Expanded(
                      flex: 3,
                      child: TextFormField(
                        initialValue: row.name,
                        decoration: InputDecoration(
                          labelText: i18n.t('light:production.dishName'),
                          errorText: duplicates.contains(row)
                              ? text('sameName')
                              : null,
                        ),
                        maxLength: 100,
                        onChanged: (value) => setState(() => row.name = value),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Expanded(
                      flex: 2,
                      child: TextFormField(
                        key: ValueKey(_priceRevision),
                        initialValue: row.price,
                        decoration: InputDecoration(
                          labelText: row.price.trim().isEmpty
                              ? text('checkPrice')
                              : text('price'),
                        ),
                        maxLength: 32,
                        onChanged: (value) => setState(() => row.price = value),
                      ),
                    ),
                    IconButton(
                      tooltip: i18n.t('common:action.delete'),
                      onPressed: () => setState(() {
                        rows.remove(row);
                        _selected.remove(row);
                      }),
                      icon: const Icon(Icons.close, size: 18),
                    ),
                  ],
                ),
              ),
            if (blank)
              CheckboxListTile(
                contentPadding: EdgeInsets.zero,
                title: Text(text('allowBlank')),
                value: _allowBlank,
                onChanged: (value) =>
                    setState(() => _allowBlank = value ?? false),
              ),
            if (merged!.length > 30)
              Text(text('tooMany'), style: TextStyle(color: t.dangerInk)),
          ],
        ],
      ),
      actions: [
        if (rows != null)
          TextButton(
            onPressed: () => setState(() => _rows = null),
            child: Text(text('back')),
          ),
        if (rows != null || !_images)
          FilledButton(
            onPressed: rows == null
                ? (_text.text.trim().isEmpty
                      ? null
                      : () => _preview(parseDishList(_text.text)))
                : (valid ? () => Navigator.pop(context, merged) : null),
            child: Text(text(rows == null ? 'read' : 'apply')),
          ),
      ],
    );
  }
}
