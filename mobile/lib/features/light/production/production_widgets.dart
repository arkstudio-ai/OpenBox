import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/app_config.dart';
import '../../../shared/widgets/app_dialog.dart';
import '../../chat/widgets/composer/picker_sheets.dart';
import 'production_api.dart';
import 'production_media.dart';

String productionTemplateLabel(I18nState i18n, String template) =>
    i18n.t('light:production.template.$template.title');

String productionStyleLabel(I18nState i18n, LightProduction task) {
  if (task.referenceExampleId != null) {
    return task.referenceTitleFor(i18n.language);
  }
  return task.template.isEmpty
      ? ''
      : productionTemplateLabel(i18n, task.template);
}

class ProductionTag extends StatelessWidget {
  const ProductionTag({super.key, required this.text});

  final String text;

  @override
  Widget build(BuildContext context) => DecoratedBox(
    decoration: BoxDecoration(
      color: context.tokens.hairSoft,
      borderRadius: BorderRadius.circular(24),
    ),
    child: Padding(
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
      child: Text(
        text,
        maxLines: 2,
        overflow: TextOverflow.ellipsis,
        style: TextStyle(color: context.tokens.ink, fontSize: 13),
      ),
    ),
  );
}

class ProductionCopyField extends StatelessWidget {
  const ProductionCopyField({
    super.key,
    required this.controller,
    required this.enabled,
    required this.hint,
    required this.onChanged,
    this.minLines = 5,
    this.maxLength = 2400,
  });

  final TextEditingController controller;
  final bool enabled;
  final String hint;
  final ValueChanged<String> onChanged;
  final int minLines;
  final int maxLength;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final border = OutlineInputBorder(
      borderSide: BorderSide(color: t.hair),
      borderRadius: BorderRadius.circular(16),
    );
    return TextField(
      key: const Key('production-script'),
      controller: controller,
      enabled: enabled,
      maxLength: maxLength,
      minLines: minLines,
      maxLines: 6,
      onChanged: onChanged,
      decoration: InputDecoration(
        hintText: hint,
        counterText: '',
        filled: true,
        fillColor: t.card,
        border: border,
        enabledBorder: border,
        focusedBorder: border.copyWith(borderSide: BorderSide(color: t.a700)),
      ),
    );
  }
}

class ProductionHeading extends StatelessWidget {
  const ProductionHeading(this.title, {super.key, this.description});

  final String title;
  final String? description;

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.start,
    children: [
      Text(
        title,
        style: TextStyle(
          color: context.tokens.ink,
          fontSize: 28,
          fontWeight: FontWeight.w800,
          height: 1.18,
        ),
      ),
      if (description case final text?) ...[
        const SizedBox(height: 6),
        Text(
          text,
          style: TextStyle(
            color: context.tokens.n800,
            fontSize: 15,
            height: 1.4,
          ),
        ),
      ],
    ],
  );
}

class ProductionPrimary extends StatelessWidget {
  const ProductionPrimary({
    super.key,
    required this.label,
    required this.onPressed,
  });

  final String label;
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return FilledButton(
      onPressed: onPressed,
      style: FilledButton.styleFrom(
        backgroundColor: t.a700,
        foregroundColor: t.bg,
        disabledBackgroundColor: t.hairSoft,
        disabledForegroundColor: t.n700,
        minimumSize: const Size.fromHeight(50),
        textStyle: const TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
      ),
      child: Text(label, textAlign: TextAlign.center),
    );
  }
}

class ProductionTemplates extends ConsumerWidget {
  const ProductionTemplates({
    super.key,
    required this.task,
    required this.selected,
    required this.onChoose,
  });

  final LightProduction task;
  final String? selected;
  final ValueChanged<String> onChoose;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final i18n = ref.watch(i18nProvider);
    final t = context.tokens;
    return Column(
      children: [
        for (final template in task.availableTemplates)
          Padding(
            padding: const EdgeInsets.only(bottom: 12),
            child: Semantics(
              selected: template == selected,
              button: true,
              child: Material(
                color: template == selected ? t.hairSoft : t.card,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(18),
                  side: BorderSide(
                    color: template == selected ? t.a700 : t.hair,
                    width: template == selected ? 1.6 : 1,
                  ),
                ),
                child: InkWell(
                  key: Key('production-template-$template'),
                  borderRadius: BorderRadius.circular(18),
                  onTap: () => onChoose(template),
                  child: Padding(
                    padding: const EdgeInsets.all(12),
                    child: Row(
                      children: [
                        if (task.kind != ProductionKind.footage) ...[
                          _TemplatePreview(
                            template: template,
                            title: template == productStory
                                ? i18n.t(
                                    'light:production.headphoneReferenceTitle',
                                  )
                                : productionTemplateLabel(i18n, template),
                            caseLabel: i18n.t(
                              template == productStory
                                  ? 'light:production.playHeadphoneReference'
                                  : 'light:production.playCase',
                            ),
                          ),
                          const SizedBox(width: 14),
                        ],
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                productionTemplateLabel(i18n, template),
                                style: TextStyle(
                                  color: t.ink,
                                  fontSize: 17,
                                  fontWeight: FontWeight.w700,
                                ),
                              ),
                              const SizedBox(height: 5),
                              Text(
                                i18n.t(
                                  'light:production.template.$template.body',
                                ),
                                style: TextStyle(
                                  color: t.n800,
                                  fontSize: 14,
                                  height: 1.45,
                                ),
                              ),
                            ],
                          ),
                        ),
                        if (template == selected) ...[
                          const SizedBox(width: 8),
                          Icon(Icons.check_circle, size: 22, color: t.a700),
                        ],
                      ],
                    ),
                  ),
                ),
              ),
            ),
          ),
        if (task.kind == ProductionKind.video)
          Padding(
            padding: const EdgeInsets.only(top: 2, bottom: 8),
            child: Text(
              i18n.t('light:production.moreTemplatesComing'),
              style: TextStyle(color: t.n700, fontSize: 13),
            ),
          ),
      ],
    );
  }
}

String? productionVideoLabel(
  I18nState i18n,
  List<VideoTierRow> options,
  ProductionVideoTier? tier,
  String? resolution,
) {
  final row = options.where((item) => item.tier == tier?.name).firstOrNull;
  if (row == null) return null;
  final quality = videoQualityLabel(i18n, row, resolution ?? row.resolution);
  return [
    videoTierLabel(i18n, row),
    if (quality.isNotEmpty) quality,
  ].join(' · ');
}

class ProductionTierPicker extends ConsumerWidget {
  const ProductionTierPicker({
    super.key,
    required this.selected,
    required this.available,
    required this.onChoose,
    this.options = const [],
    this.selectedResolution,
    this.onChooseProduct,
    this.forInsert = false,
  });

  final ProductionVideoTier? selected;
  final Set<ProductionVideoTier> available;
  final ValueChanged<ProductionVideoTier>? onChoose;
  final List<VideoTierRow> options;
  final String? selectedResolution;
  final void Function(ProductionVideoTier, String)? onChooseProduct;
  final bool forInsert;

  Future<void> _open(BuildContext context, I18nState i18n) async {
    if (options.isNotEmpty) {
      await showProductVideoTierPicker(
        context,
        i18n,
        options,
        selectedTier: selected?.name,
        selectedResolution: selectedResolution,
        onPick: (row, resolution) {
          final tier = ProductionVideoTier.fromId(row.tier);
          if (tier != null &&
              (tier != selected || resolution != selectedResolution)) {
            onChooseProduct?.call(tier, resolution);
          }
        },
      );
      return;
    }
    const legacyTiers = [
      ProductionVideoTier.fast,
      ProductionVideoTier.medium,
      ProductionVideoTier.high,
    ];
    final title = i18n.t('light:production.videoTier.title');
    final theme = context.tokens;
    final tier = await showAppSheet<ProductionVideoTier>(
      context,
      (sheet) => AppDialogFrame(
        title: title,
        sheet: true,
        body: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            for (final item in legacyTiers) ...[
              if (item != legacyTiers.first)
                Divider(height: 1, color: theme.hair),
              ListTile(
                key: Key('production-model-${item.name}'),
                enabled: available.contains(item),
                selected: item == selected,
                selectedColor: theme.ink,
                contentPadding: const EdgeInsets.symmetric(horizontal: 4),
                minTileHeight: 52,
                title: Text(item.label(i18n)),
                trailing: item == selected
                    ? Icon(Icons.check_rounded, color: theme.a700, size: 21)
                    : null,
                onTap: available.contains(item)
                    ? () => Navigator.pop(sheet, item)
                    : null,
              ),
            ],
            if (available.length < legacyTiers.length)
              Padding(
                padding: const EdgeInsets.fromLTRB(4, 6, 4, 8),
                child: Text(
                  i18n.t('light:production.videoTier.unavailable'),
                  style: TextStyle(color: theme.n700, fontSize: 12),
                ),
              ),
          ],
        ),
      ),
    );
    if (context.mounted && tier != null && tier != selected) {
      onChoose?.call(tier);
    }
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final i18n = ref.watch(i18nProvider);
    final value = options.isEmpty
        ? selected?.label(i18n)
        : productionVideoLabel(i18n, options, selected, selectedResolution);
    final enabled = options.isEmpty
        ? onChoose != null
        : onChooseProduct != null;
    return ProductionSettingRow(
      key: const Key('production-tier-picker'),
      icon: Icons.movie_creation_outlined,
      label: i18n.t('light:production.videoTier.title'),
      detail: forInsert ? i18n.t('light:production.videoTier.forInsert') : null,
      value: value ?? i18n.t('light:production.videoTier.choose'),
      onTap: enabled ? () => _open(context, i18n) : null,
    );
  }
}

Future<ProductionMusic?> chooseProductionMusic(
  BuildContext context,
  I18nState i18n,
  ProductionMusic selected,
) {
  final theme = context.tokens;
  final title = i18n.t('light:production.music.title');
  return showAppSheet<ProductionMusic>(
    context,
    (sheet) => AppDialogFrame(
      title: title,
      sheet: true,
      body: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          for (final style in ProductionMusic.values) ...[
            if (style != ProductionMusic.values.first)
              Divider(height: 1, color: theme.hair),
            ListTile(
              key: Key('production-music-${style.name}'),
              selected: selected == style,
              selectedColor: theme.ink,
              contentPadding: const EdgeInsets.symmetric(horizontal: 4),
              minTileHeight: 52,
              title: Text(style.label(i18n)),
              trailing: selected == style
                  ? Icon(Icons.check_rounded, color: theme.a700, size: 21)
                  : null,
              onTap: () => Navigator.pop(sheet, style),
            ),
          ],
        ],
      ),
    ),
  );
}

class ProductionSettingRow extends StatelessWidget {
  const ProductionSettingRow({
    super.key,
    required this.icon,
    required this.label,
    this.value,
    this.detail,
    this.detailMaxLines,
    this.minTileHeight = 50,
    this.onTap,
  });

  final IconData icon;
  final String label;
  final String? value, detail;
  final int? detailMaxLines;
  final double minTileHeight;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return ListTile(
      contentPadding: const EdgeInsets.fromLTRB(16, 2, 12, 2),
      minTileHeight: minTileHeight,
      minLeadingWidth: 22,
      horizontalTitleGap: 12,
      leading: Icon(icon, color: t.ink, size: 21),
      title: Text(
        label,
        style: TextStyle(
          color: t.ink,
          fontSize: 15,
          fontWeight: FontWeight.w700,
        ),
      ),
      subtitle: detail == null
          ? null
          : Text(
              detail!,
              maxLines: detailMaxLines,
              overflow: detailMaxLines == null ? null : TextOverflow.ellipsis,
              style: TextStyle(color: t.n700, fontSize: 12),
            ),
      trailing: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (value case final value?) ...[
            Text(value, style: TextStyle(color: t.ink, fontSize: 15)),
            const SizedBox(width: 4),
          ],
          Icon(Icons.chevron_right_rounded, color: t.n700, size: 20),
        ],
      ),
      onTap: onTap,
    );
  }
}

class _TemplatePreview extends StatelessWidget {
  const _TemplatePreview({
    required this.template,
    required this.title,
    required this.caseLabel,
  });

  final String template;
  final String title;
  final String caseLabel;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final recipe = const [
      productStory,
      shortcutStory,
      'soda_story',
      'silk_road',
    ].contains(template);
    final asset = switch (template) {
      productStory => headphoneAdPoster,
      shortcutStory => shortcutStoryPoster,
      'soda_story' => sodaStoryPoster,
      'silk_road' => silkRoadPoster,
      _ => null,
    };
    final fallback = ColoredBox(
      color: t.surface,
      child: Icon(
        template == galleryWishes ? Icons.auto_awesome : Icons.restaurant_menu,
        color: t.ink,
      ),
    );
    return ClipRRect(
      borderRadius: BorderRadius.circular(12),
      child: SizedBox(
        width: 88,
        height: 116,
        child: Stack(
          fit: StackFit.expand,
          children: [
            if (asset != null)
              Image.asset(asset, fit: BoxFit.cover)
            else
              fallback,
            if (recipe)
              Center(
                child: IconButton.filled(
                  key: Key(switch (template) {
                    productStory => 'production-headphone-preview',
                    shortcutStory => 'production-shortcut-preview',
                    'soda_story' => 'production-soda-preview',
                    'silk_road' => 'production-silk-road-preview',
                    _ => 'production-case-preview',
                  }),
                  tooltip: caseLabel,
                  style: IconButton.styleFrom(
                    backgroundColor: Colors.white,
                    foregroundColor: const Color(0xff3e3929),
                  ),
                  onPressed: () => showProductionVideo(
                    context,
                    switch (template) {
                      productStory => headphoneAdVideo,
                      shortcutStory => shortcutStoryVideo,
                      'soda_story' => sodaStoryVideo,
                      'silk_road' => silkRoadVideo,
                      _ => crawfishCaseVideo,
                    },
                    bundled: true,
                    title: title,
                  ),
                  icon: const Icon(Icons.play_arrow),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class ProductionMediaStrip extends StatelessWidget {
  const ProductionMediaStrip({
    super.key,
    required this.media,
    this.height = 100,
  });

  final List<ProductionMedia> media;
  final double height;

  @override
  Widget build(BuildContext context) {
    final visible = media.take(3).toList();
    if (visible.isEmpty) return const SizedBox.shrink();
    return SizedBox(
      height: height,
      child: visible.length == 1
          ? Center(
              child: FractionallySizedBox(
                widthFactor: .5,
                heightFactor: 1,
                child: ProductionThumbnail(media: visible.single),
              ),
            )
          : Row(
              spacing: 8,
              children: [
                for (final item in visible)
                  Expanded(
                    key: ValueKey(item.id),
                    child: ProductionThumbnail(media: item),
                  ),
              ],
            ),
    );
  }
}

class ProductionDishes extends ConsumerWidget {
  const ProductionDishes({
    super.key,
    required this.dishes,
    required this.onChange,
  });

  final List<ProductionDish> dishes;
  final ValueChanged<List<ProductionDish>> onChange;

  Future<void> _edit(BuildContext context, int? index) async {
    final edited = await showAppDialog<ProductionDish>(
      context,
      (_) => _DishDialog(dish: index == null ? null : dishes[index]),
    );
    if (edited == null || !context.mounted) return;
    final next = [...dishes];
    if (index == null) {
      next.add(edited);
    } else if (edited.name.isEmpty) {
      next.removeAt(index);
    } else {
      next[index] = edited;
    }
    onChange(next);
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final i18n = ref.watch(i18nProvider);
    final t = context.tokens;
    return Material(
      color: t.card,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(14),
        side: BorderSide(color: t.hair),
      ),
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          for (final (index, dish) in dishes.indexed) ...[
            ListTile(
              onTap: () => _edit(context, index),
              title: Text(dish.name),
              trailing: Text(
                dish.price.isEmpty
                    ? i18n.t('light:production.dishPrice')
                    : dish.price,
                style: TextStyle(color: dish.price.isEmpty ? t.n700 : t.ink),
              ),
            ),
            Divider(height: 1, color: t.hair),
          ],
          TextButton.icon(
            key: const Key('production-dish-add'),
            style: TextButton.styleFrom(
              foregroundColor: t.ink,
              minimumSize: const Size(0, 48),
              shape: const StadiumBorder(),
            ),
            onPressed: dishes.length >= 30 ? null : () => _edit(context, null),
            icon: const Icon(Icons.add, size: 20),
            label: Text(i18n.t('light:production.addDish')),
          ),
        ],
      ),
    );
  }
}

class _DishDialog extends ConsumerStatefulWidget {
  const _DishDialog({required this.dish});

  final ProductionDish? dish;

  @override
  ConsumerState<_DishDialog> createState() => _DishDialogState();
}

class _DishDialogState extends ConsumerState<_DishDialog> {
  late final _name = TextEditingController(text: widget.dish?.name);
  late final _price = TextEditingController(text: widget.dish?.price);

  @override
  void dispose() {
    _name.dispose();
    _price.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final i18n = ref.watch(i18nProvider);
    return AppDialogFrame(
      title: i18n.t(
        widget.dish == null
            ? 'light:production.addDish'
            : 'light:production.editDish',
      ),
      body: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          TextField(
            key: const Key('production-dish-name'),
            controller: _name,
            autofocus: true,
            maxLength: 100,
            textInputAction: TextInputAction.next,
            onChanged: (_) => setState(() {}),
            decoration: InputDecoration(
              labelText: i18n.t('light:production.dishName'),
              counterText: '',
            ),
          ),
          TextField(
            key: const Key('production-dish-price'),
            controller: _price,
            maxLength: 32,
            decoration: InputDecoration(
              labelText: i18n.t('light:production.dishPrice'),
              counterText: '',
            ),
          ),
        ],
      ),
      actions: [
        if (widget.dish != null)
          TextButton(
            onPressed: () =>
                Navigator.pop(context, const ProductionDish('', '')),
            child: Text(i18n.t('light:production.remove')),
          ),
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: Text(i18n.t('common:action.cancel')),
        ),
        FilledButton(
          key: const Key('production-dish-save'),
          onPressed: _name.text.trim().isEmpty
              ? null
              : () => Navigator.pop(
                  context,
                  ProductionDish(_name.text.trim(), _price.text.trim()),
                ),
          child: Text(i18n.t('common:action.save')),
        ),
      ],
    );
  }
}
