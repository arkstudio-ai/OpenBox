import 'package:flutter/material.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/widgets/app_dialog.dart';
import 'production_widgets.dart';

class ProductionFilmSetting extends StatelessWidget {
  const ProductionFilmSetting({
    super.key,
    required this.enabled,
    required this.i18n,
    required this.onChanged,
  });
  final bool enabled;
  final I18nState i18n;
  final ValueChanged<bool>? onChanged;

  @override
  Widget build(BuildContext context) {
    String t(String key) => i18n.t('light:production.renderOptions.$key');
    return SwitchListTile.adaptive(
      key: const Key('production-perfect-film'),
      title: Text(t('perfect')),
      subtitle: Text(t(enabled ? 'on' : 'off')),
      value: enabled,
      onChanged: onChanged == null
          ? null
          : (next) async {
              if (!next) {
                onChanged!(false);
                return;
              }
              final accepted = await confirmAppAction(
                context,
                title: t('confirmTitle'),
                body: Text("${t('confirmBody')}\n\n${t('impact')}"),
                cancel: t('cancelEnable'),
                confirm: t('enable'),
                confirmKey: const Key('production-perfect-confirm'),
              );
              if (context.mounted && accepted) onChanged!(true);
            },
    );
  }
}

class ProductionLanguageButton extends StatelessWidget {
  const ProductionLanguageButton({
    super.key,
    required this.language,
    required this.i18n,
    required this.onChanged,
  });
  final String language;
  final I18nState i18n;
  final ValueChanged<String>? onChanged;
  String t(String key) => i18n.t('light:production.renderOptions.$key');

  @override
  Widget build(BuildContext context) {
    return ProductionSettingRow(
      key: const Key('production-output-language'),
      icon: Icons.translate,
      label: t('language'),
      value: language.isEmpty ? t('auto') : language,
      onTap: onChanged == null
          ? null
          : () async {
              final value = await showAppSheet<String>(
                context,
                (_) => _LanguageDialog(language: language, i18n: i18n),
              );
              if (context.mounted && value != null && value != language) {
                onChanged!(value);
              }
            },
    );
  }
}

class _LanguageDialog extends StatefulWidget {
  const _LanguageDialog({required this.language, required this.i18n});
  final String language;
  final I18nState i18n;
  @override
  State<_LanguageDialog> createState() => _LanguageDialogState();
}

class _LanguageDialogState extends State<_LanguageDialog> {
  late bool custom = widget.language.isNotEmpty;
  late final controller = TextEditingController(text: widget.language);
  String t(String key) => widget.i18n.t('light:production.renderOptions.$key');
  @override
  void dispose() {
    controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final locale = widget.i18n.locale;
    final name = switch (locale.languageCode) {
      'zh' => '简体中文',
      'vi' => 'Tiếng Việt',
      'en' => 'English',
      _ => locale.toLanguageTag(),
    };
    final canSave = !custom || controller.text.trim().isNotEmpty;
    void save() => Navigator.pop(context, custom ? controller.text.trim() : '');
    return AppDialogFrame(
      sheet: true,
      title: t('language'),
      body: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(t('scope')),
          const SizedBox(height: 16),
          SegmentedButton<bool>(
            showSelectedIcon: false,
            segments: [
              ButtonSegment(value: false, label: Text(t('follow'))),
              ButtonSegment(
                value: true,
                label: Text(
                  t('custom'),
                  key: const Key('production-language-manual'),
                ),
              ),
            ],
            selected: {custom},
            onSelectionChanged: (v) => setState(() => custom = v.single),
          ),
          const SizedBox(height: 16),
          if (custom)
            TextField(
              key: const Key('production-language-input'),
              autofocus: true,
              controller: controller,
              maxLength: 80,
              decoration: InputDecoration(
                labelText: t('field'),
                hintText: t('hint'),
                counterText: '',
              ),
              textInputAction: TextInputAction.done,
              onSubmitted: (_) {
                if (canSave) save();
              },
              onChanged: (_) => setState(() {}),
            )
          else
            Text("${t('current')} · $name"),
        ],
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: Text(widget.i18n.t('common:action.cancel')),
        ),
        TextButton(
          key: const Key('production-language-save'),
          onPressed: canSave ? save : null,
          child: Text(t('save')),
        ),
      ],
    );
  }
}

class ProductionSettingsBar extends StatelessWidget {
  const ProductionSettingsBar({
    super.key,
    required this.title,
    required this.summary,
    required this.onTap,
  });

  final String title;
  final String summary;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final border = BorderRadius.circular(14);
    return Material(
      color: t.card,
      shape: RoundedRectangleBorder(
        borderRadius: border,
        side: BorderSide(color: t.hair),
      ),
      child: InkWell(
        key: const Key('production-settings'),
        borderRadius: border,
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          child: Row(
            children: [
              Icon(Icons.tune_rounded, color: t.n700, size: 19),
              const SizedBox(width: 9),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      title,
                      style: TextStyle(
                        color: t.ink,
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                    Text(
                      summary,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(color: t.n700, fontSize: 12),
                    ),
                  ],
                ),
              ),
              Icon(Icons.chevron_right, size: 18, color: t.n700),
            ],
          ),
        ),
      ),
    );
  }
}

String productionDurationLabel(
  I18nState i18n,
  int value, {
  required bool hasTemplate,
  double? templateDuration,
  bool showCustom = false,
}) {
  String seconds(num value) => i18n.t(
    'light:production.settingControls.seconds',
    vars: {'seconds': value},
  );
  if (value != 0) {
    return showCustom
        ? '${i18n.t('light:production.settingControls.customDuration')} · ${seconds(value)}'
        : seconds(value);
  }
  if (!hasTemplate) return seconds(15);
  final label = i18n.t('light:production.settingControls.templateDuration');
  return templateDuration == null
      ? label
      : '$label · ${seconds(templateDuration == templateDuration.roundToDouble() ? templateDuration.toInt() : templateDuration)}';
}

class ProductionDurationPicker extends StatelessWidget {
  const ProductionDurationPicker({
    super.key,
    required this.i18n,
    required this.seconds,
    required this.hasTemplate,
    required this.onChanged,
    this.templateDuration,
    this.locked = false,
  });

  final I18nState i18n;
  final int seconds;
  final bool hasTemplate;
  final double? templateDuration;
  final bool locked;
  final ValueChanged<int>? onChanged;

  String _text(String key) => i18n.t('light:production.settingControls.$key');

  Future<void> _choose(BuildContext context, int next) async {
    if (next == seconds) return;
    if (hasTemplate && next != 0 && next != templateDuration?.round()) {
      final confirmed = await confirmAppAction(
        context,
        title: _text('durationWarningTitle'),
        body: Text(_text('durationWarning')),
        cancel: _text('keepDuration'),
        confirm: _text('changeDuration'),
      );
      if (!confirmed || !context.mounted) return;
    }
    onChanged?.call(next);
  }

  @override
  Widget build(BuildContext context) {
    final selected = seconds == 0 && !hasTemplate ? 15 : seconds;
    return Padding(
      padding: const EdgeInsets.fromLTRB(14, 10, 14, 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            _text('duration'),
            style: const TextStyle(fontWeight: FontWeight.w700),
          ),
          const SizedBox(height: 6),
          Wrap(
            spacing: 6,
            runSpacing: 4,
            children: [
              for (final value in [
                if (hasTemplate) 0,
                if (!locked) ...[15, 30],
              ])
                ChoiceChip(
                  key: Key('production-duration-$value'),
                  label: Text(
                    productionDurationLabel(
                      i18n,
                      value,
                      hasTemplate: hasTemplate,
                      templateDuration: templateDuration,
                    ),
                  ),
                  selected: selected == value,
                  onSelected: onChanged == null
                      ? null
                      : (_) => _choose(context, value),
                ),
              if (!locked)
                ChoiceChip(
                  key: const Key('production-duration-custom'),
                  label: Text(
                    ![0, 15, 30].contains(seconds)
                        ? productionDurationLabel(
                            i18n,
                            seconds,
                            hasTemplate: hasTemplate,
                          )
                        : _text('customDuration'),
                  ),
                  selected: ![0, 15, 30].contains(seconds),
                  onSelected: onChanged == null
                      ? null
                      : (_) async {
                          final value = await showAppSheet<int>(
                            context,
                            (_) => _DurationEntry(i18n: i18n, seconds: seconds),
                          );
                          if (value != null && context.mounted) {
                            await _choose(context, value);
                          }
                        },
                ),
            ],
          ),
        ],
      ),
    );
  }
}

class _DurationEntry extends StatefulWidget {
  const _DurationEntry({required this.i18n, required this.seconds});
  final I18nState i18n;
  final int seconds;

  @override
  State<_DurationEntry> createState() => _DurationEntryState();
}

class _DurationEntryState extends State<_DurationEntry> {
  late final _controller = TextEditingController(
    text: widget.seconds > 0 ? widget.seconds.toString() : '',
  );
  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    String t(String key) =>
        widget.i18n.t('light:production.settingControls.$key');
    final seconds = int.tryParse(_controller.text.trim());
    return AppDialogFrame(
      sheet: true,
      title: t('customDuration'),
      body: TextField(
        key: const Key('production-custom-duration-input'),
        controller: _controller,
        autofocus: true,
        maxLength: 3,
        keyboardType: TextInputType.number,
        decoration: InputDecoration(
          labelText: t('durationRange'),
          counterText: '',
        ),
        onChanged: (_) => setState(() {}),
      ),
      actions: [
        FilledButton(
          key: const Key('production-custom-duration-confirm'),
          onPressed: seconds != null && seconds >= 1 && seconds <= 180
              ? () => Navigator.pop(context, seconds)
              : null,
          child: Text(widget.i18n.t('common:action.confirm')),
        ),
      ],
    );
  }
}
