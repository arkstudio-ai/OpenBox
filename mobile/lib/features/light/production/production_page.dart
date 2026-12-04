import 'dart:async';

import 'package:flutter/foundation.dart'
    show TargetPlatform, defaultTargetPlatform, listEquals;
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:image_picker/image_picker.dart';

import '../../../shared/api/api_error.dart';
import '../../../shared/appearance/tokens.dart';
import '../../../shared/download/asset_download.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/app_config.dart';
import '../../../shared/router/paths.dart';
import '../../../shared/widgets/app_dialog.dart';
import '../../../shared/widgets/toast.dart';
import '../../chat/state/chat_session_controller.dart';
import '../../chat/state/config_providers.dart';
import '../../chat/widgets/composer/picker_sheets.dart';
import '../api/light_api.dart';
import '../widgets/light_input_bar.dart';
import 'dish_import_sheet.dart';
import 'production_api.dart';
import 'production_examples.dart';
import 'production_media.dart';
import 'production_narration.dart';
import 'production_promotion.dart';
import 'production_settings.dart';
import 'production_shot_models.dart';
import 'production_shots.dart';
import 'production_stages.dart';
import 'production_voice.dart';
import 'production_widgets.dart';

class ProductionPage extends ConsumerStatefulWidget {
  const ProductionPage({super.key, required this.sessionId, this.initial});

  final String sessionId;
  final LightProduction? initial;

  @override
  ConsumerState<ProductionPage> createState() => _ProductionPageState();
}

class _ProductionPageState extends ConsumerState<ProductionPage> {
  final _shop = TextEditingController();
  final _script = TextEditingController();
  final _posterTitle = TextEditingController();
  final _posterSubtitle = TextEditingController();
  final _productName = TextEditingController();
  final _pending = <String, Object?>{};
  final _draftToken = productionRequestId();
  late bool _newDraft = widget.sessionId.isEmpty;
  bool _draftAttached = false;
  String _defaultDraftShop = '';
  bool _confirmingExit = false;
  bool _leaving = false;
  (int, Offset)? _edgeBack;
  LightProduction? _task;
  Future<LightProduction>? _creating;
  Future<bool>? _saving;
  Timer? _autosave;
  Timer? _poll;
  bool _busy = false;
  Future<void>? _refreshing;
  LightProduction? _beforeAdvanced;
  bool _advancedUpdated = false;
  bool _inAgent = false;
  bool _confirmingAssembly = false;

  bool _redoNarration(LightProduction task) =>
      _pending['redo_narration'] as bool? ?? task.redoNarration;
  double? _uploadProgress;
  Object? _error;
  int _snapshot = 0;
  ({String action, String id, int revision})? _request;
  ({List<String> assets, String id})? _menuRequest;

  LightProductionApi get _api => ref.read(lightProductionApiProvider);
  I18nState get _i18n => ref.read(i18nProvider);
  String get _sessionId => _task?.sessionId ?? widget.sessionId;
  bool get _imagesOnly => _task?.kind.imagesOnly ?? false;
  bool get _asksBeforeExit =>
      _task?.status == 'draft' ||
      (_task?.working == true &&
          const {'copy', 'recognize'}.contains(_task?.phase));
  List<ProductionDish> get _dishes =>
      _pending['dishes'] is List<Map<String, String>>
      ? (_pending['dishes']! as List<Map<String, String>>)
            .map(ProductionDish.fromJson)
            .toList()
      : _task?.dishes ?? const [];

  @override
  void initState() {
    super.initState();
    final initial = widget.initial;
    if (initial != null && initial.sessionId == widget.sessionId) {
      if (_newDraft) _defaultDraftShop = initial.shop;
      _readTask(initial);
    }
    if (_sessionId.isNotEmpty) unawaited(_refresh());
    _poll = Timer.periodic(const Duration(seconds: 3), (_) {
      if ((_task?.working == true || _task?.shotWorkspace?.active == true) &&
          !_inAgent &&
          !_busy &&
          _saving == null) {
        unawaited(_refresh());
      }
    });
  }

  void _readTask(LightProduction task) {
    if ((_task?.revision ?? 0) > task.revision) return;
    _task = task;
    if (!_pending.containsKey('shop') && _shop.text.trim() != task.shop) {
      _shop.text = task.shop;
    }
    if (!_pending.containsKey('product_name') &&
        _productName.text.trim() != task.productName) {
      _productName.text = task.productName;
    }
    if (!_pending.containsKey('poster_title') &&
        _posterTitle.text.trim() != task.posterTitle) {
      _posterTitle.text = task.posterTitle;
    }
    if (!_pending.containsKey('poster_subtitle') &&
        _posterSubtitle.text.trim() != task.posterSubtitle) {
      _posterSubtitle.text = task.posterSubtitle;
    }
    final field = task.remake ? 'reference_copy' : 'script';
    final copy = task.remake ? task.referenceCopy : task.script;
    if (!_pending.containsKey(field) && _script.text.trim() != copy) {
      _script.text = copy;
    }
  }

  void _receive(LightProduction task, {bool fromRefresh = false}) {
    if (mounted) {
      final offerAssembly =
          _task?.shotWorkspace?.active == true &&
          _task?.shotWorkspace?.composing != true &&
          task.shotWorkspace?.canCompose == true;
      setState(() {
        _snapshot++;
        _readTask(task);
        _error = null;
        final before = fromRefresh ? _beforeAdvanced : null;
        final updated = _task!;
        if (before != null &&
            (updated.agentRevision > before.agentRevision ||
                updated.output?.id != before.output?.id ||
                !_sameShotVersions(before, updated))) {
          _beforeAdvanced = null;
          _advancedUpdated = true;
        }
      });
      if (offerAssembly) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted && ModalRoute.of(context)?.isCurrent == true) {
            unawaited(_confirmAssembly());
          }
        });
      }
    }
  }

  bool _sameShotVersions(LightProduction before, LightProduction updated) {
    final previous = before.shotWorkspace?.shots ?? const [];
    final current = updated.shotWorkspace?.shots ?? const [];
    if (previous.length != current.length) return false;
    for (var i = 0; i < previous.length; i++) {
      if (previous[i].index != current[i].index ||
          previous[i].version?.id != current[i].version?.id) {
        return false;
      }
    }
    return true;
  }

  Future<void> _shotDetail(ProductionShot shot) async {
    final task = _task!;
    final version = shot.version;
    if (version == null) return;
    final updated = await Navigator.push<LightProduction>(
      context,
      MaterialPageRoute(
        builder: (_) => ProductionShotPage(
          task: task,
          shot: shot,
          version: version,
          editable:
              shot.editable &&
              task.shotWorkspace?.active == false &&
              !task.working,
        ),
      ),
    );
    if (!mounted) return;
    if (updated == null) {
      await _refresh();
      return;
    }
    _receive(updated);
    if (updated.shotWorkspace?.canCompose == true) await _confirmAssembly();
  }

  void _versionHistory() {
    final task = _task!;
    unawaited(
      Navigator.push<void>(
        context,
        MaterialPageRoute(builder: (_) => ProductionVersionsPage(task: task)),
      ),
    );
  }

  Future<void> _confirmAssembly() async {
    final snapshot = _task!;
    final work = snapshot.shotWorkspace;
    if (_confirmingAssembly || _busy || work?.canCompose != true) return;
    _confirmingAssembly = true;
    try {
      final accepted = await confirmProductionAssembly(context, _i18n, work!);
      if (!mounted || accepted != true) return;
      await _perform(() async {
        final versions = work.pending.map((shot) => shot.version!.id).toList();
        _receive(
          await _api.shotAction(
            snapshot,
            'compose',
            productionRequestId(),
            versions: versions,
          ),
        );
      });
    } finally {
      _confirmingAssembly = false;
    }
  }

  Future<void> _refresh({bool alert = false}) => _refreshing ??= _load(
    alert: alert,
  ).whenComplete(() => _refreshing = null);

  Future<void> _load({required bool alert}) async {
    final sessionId = _sessionId;
    if (sessionId.isEmpty) return;
    final snapshot = _snapshot;
    try {
      final task = await _api.get(sessionId);
      if (_saving == null && _snapshot == snapshot) {
        _receive(task, fromRefresh: true);
      }
    } catch (error) {
      if (mounted) {
        if (_task == null) {
          setState(() => _error = error);
        } else if (alert) {
          _notify(error);
        }
      }
    }
  }

  void _notify(Object error) =>
      ref.read(toastProvider.notifier).error(productionErrorText(_i18n, error));

  void _stage(
    String key,
    Object? value, {
    Map<String, Object?> also = const {},
  }) {
    if (!mounted) return;
    setState(() {
      if (_sessionId.isEmpty &&
          key == 'shop' &&
          (value as String).trim() == _task!.shop) {
        _pending.remove(key);
      } else {
        _pending[key] = value;
      }
      _pending.addAll(also);
    });
    _scheduleSave();
  }

  void _scheduleSave() {
    _autosave?.cancel();
    if (_pending.isNotEmpty && !_confirmingExit) {
      _autosave = Timer(
        const Duration(milliseconds: 480),
        () => unawaited(_flush()),
      );
    }
  }

  Future<bool> _flush() {
    _autosave?.cancel();
    return _saving ??= _saveEdits().whenComplete(() => _saving = null);
  }

  Future<LightProduction> _ensureDraft() async {
    final task = _task!;
    if (task.sessionId.isNotEmpty) return task;
    return _creating ??= _api
        .create(task.kind, brief: task.brief, draftToken: _draftToken)
        .then((saved) {
          _draftAttached = true;
          _receive(saved);
          return saved;
        })
        .whenComplete(() => _creating = null);
  }

  Future<LightProduction> _edit(
    LightProduction task,
    Map<String, Object?> fields,
  ) async {
    if (task.sessionId.isEmpty) task = await _ensureDraft();
    final editing = task.status == 'draft';
    final updated = await _api.edit(
      task,
      fields,
      draftToken: editing ? _draftToken : null,
    );
    if (editing) {
      _draftAttached = true;
    }
    return updated;
  }

  Future<bool> _saveEdits() async {
    while (mounted && _pending.isNotEmpty && _task != null) {
      final changes = Map<String, Object?>.of(_pending);
      try {
        final task = await _ensureDraft();
        if (!mounted) return false;
        final saved = await _edit(task, changes);
        if (!mounted) return false;
        final chatChanged =
            changes.containsKey('chat_tier') ||
            changes.containsKey('chat_model');
        if (chatChanged) {
          ref.invalidate(pickedModelProvider(task.sessionId));
        }
        if (changes.containsKey('video_tier')) {
          ref.invalidate(pickedVideoProvider(task.sessionId));
        }
        if (chatChanged || changes.containsKey('video_tier')) {
          ref.invalidate(chatSessionProvider(task.sessionId));
        }
        final videoSelectionChanged =
            changes.containsKey('video_resolution') &&
            (changes['video_tier'] != _pending['video_tier'] ||
                changes['video_resolution'] != _pending['video_resolution']);
        for (final change in changes.entries) {
          if (videoSelectionChanged &&
              (change.key == 'video_tier' ||
                  change.key == 'video_resolution')) {
            continue;
          }
          if (_pending[change.key] == change.value) _pending.remove(change.key);
        }
        _receive(saved);
      } catch (error) {
        if (mounted) {
          if (apiErrorOf(error)?.code == 'LIGHT_PRODUCTION_CHANGED') {
            // Keep the user's unsaved text; obtain the new revision before another explicit save.
            try {
              _receive(await _api.get(_sessionId));
            } catch (_) {}
          }
          if (mounted) {
            setState(() => _error = error);
            _notify(error);
          }
        }
        return false;
      }
    }
    return mounted;
  }

  Future<void> _perform(Future<void> Function() work) async {
    if (_busy || _task == null) return;
    setState(() => _busy = true);
    try {
      if (await _flush() && mounted) await work();
    } catch (error) {
      if (mounted) {
        _notify(error);
        await _refresh();
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _send(String action) async {
    final task = await _ensureDraft();
    final previous = _request;
    final same =
        previous?.action == action && previous?.revision == task.revision;
    final id = same ? previous!.id : productionRequestId();
    _request = (action: action, id: id, revision: task.revision);
    final preparing = action == 'prepare';
    final review = action == 'render' && task.templateScriptReview;
    if (review) {
      if (!mounted) return;
      final approved = await confirmAppAction(
        context,
        title: _text('settingControls.keepTemplateScript'),
        body: Text(task.script),
        cancel: _text('settingControls.backToScript'),
        confirm: _text('settingControls.keepTemplateScript'),
      );
      if (!approved) return;
    }
    final updated = await _api.action(
      task,
      action,
      id,
      draftToken: preparing ? _draftToken : null,
      keepTemplateScript: review,
    );
    if (preparing) {
      _draftAttached = true;
    } else {
      _newDraft = false;
      _draftAttached = false;
    }
    _request = null;
    _receive(updated);
  }

  Future<void> _goTo(String page) async =>
      _receive(await _edit(_task!, {'page': page}));

  Future<void> _prepareImageReview() async {
    if (!mounted) return;
    final review = _task!;
    final menuNeedsReading =
        review.kind == ProductionKind.menu &&
        review.materials.isNotEmpty &&
        review.dishes.isEmpty;
    if (review.kind == ProductionKind.poster || menuNeedsReading) {
      await _send('prepare');
    }
  }

  Future<bool> _chooseExample(String id) async {
    var saved = false;
    await _perform(() async {
      final task = _task!;
      final advance = task.kind == ProductionKind.video && !task.templateTrial;
      final changes = <String, Object?>{
        'reference_example_id': id,
        if (advance) 'page': task.templateFirst ? 'materials' : 'review',
      };
      try {
        _receive(await _edit(task, changes));
      } catch (error) {
        final api = apiErrorOf(error);
        if (api?.code != 'LIGHT_TEMPLATE_DURATION_CONFLICT') rethrow;
        if (!mounted) return;
        final choice = await _resolveDurationConflict(api!);
        if (choice == null || !mounted) return;
        _receive(
          await _edit(_task!, {...changes, 'template_duration_choice': choice}),
        );
      }
      saved = true;
    });
    return saved;
  }

  Future<String?> _resolveDurationConflict(ApiError error) {
    final next = error.meta['template_duration'];
    final current = error.meta['current_duration'];
    final canKeep = error.meta['can_keep'] == true;
    final vars = {'current': current, 'seconds': next};
    return showAppDialog<String>(
      context,
      (dialog) => AppDialogFrame(
        title: _text(
          next == null
              ? 'settingControls.templateChangeUnknown'
              : 'settingControls.templateChangeTitle',
          vars: vars,
        ),
        body: Text(
          _text(
            canKeep
                ? 'settingControls.templateChangeBody'
                : 'settingControls.templateChangeLocked',
            vars: vars,
          ),
        ),
        actions: [
          OutlinedButton(
            onPressed: () => Navigator.pop(dialog, canKeep ? 'keep' : null),
            child: Text(
              _text(
                canKeep
                    ? 'settingControls.templateKeepCurrent'
                    : 'settingControls.templateChooseAnother',
                vars: vars,
              ),
            ),
          ),
          FilledButton(
            key: const Key('production-follow-template-duration'),
            onPressed: () => Navigator.pop(dialog, 'template'),
            child: Text(
              _text(
                next == null
                    ? 'settingControls.templateDuration'
                    : 'settingControls.templateUseDuration',
                vars: vars,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Future<void> _skipTemplate() => _perform(() async {
    final task = _task!;
    if (task.kind != ProductionKind.video || task.page != 'style') return;
    FocusManager.instance.primaryFocus?.unfocus();
    _receive(
      await _edit(task, {
        'page': task.templateFirst && task.materials.isEmpty
            ? 'materials'
            : 'review',
        'template': '',
        'reference_example_id': '',
      }),
    );
  });

  Future<void> _next() => _perform(() async {
    final task = _task!;
    FocusManager.instance.primaryFocus?.unfocus();
    switch (task.page) {
      case 'materials':
        await _goTo(task.templateFirst ? 'review' : 'style');
      case 'style' when task.kind == ProductionKind.footage:
        if (task.redoNarration) {
          await _reviewNarration(task);
        } else {
          await _send('render');
        }
      case 'style':
        await _goTo(task.templateFirst ? 'materials' : 'review');
        if (!task.templateFirst) await _prepareImageReview();
      default:
        await _send(
          task.requiresStoryboardPreview && !task.remakePrepared
              ? 'prepare'
              : 'render',
        );
    }
  });

  Future<void> _reviewNarration(LightProduction task) async {
    final rendered = await Navigator.of(context).push<LightProduction>(
      MaterialPageRoute(builder: (_) => NarrationReviewPage(task: task)),
    );
    if (!mounted) return;
    if (rendered != null) {
      _newDraft = false;
      _draftAttached = false;
      _receive(rendered);
    } else {
      await _refresh();
    }
  }

  void _leave({bool home = false}) {
    setState(() => _leaving = true);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      if (!home && context.canPop()) {
        context.pop();
      } else {
        context.go(Paths.home);
      }
    });
  }

  Future<void> _back({bool home = false}) async {
    if (_busy || _confirmingExit || _leaving) return;
    if (!_asksBeforeExit) {
      _leave(home: home);
      return;
    }
    _confirmingExit = true;
    _autosave?.cancel();
    FocusManager.instance.primaryFocus?.unfocus();
    try {
      final task = _task!;
      final canSave =
          !_newDraft ||
          task.brief.trim().isNotEmpty ||
          _shop.text.trim() != _defaultDraftShop.trim() ||
          _posterTitle.text.trim().isNotEmpty ||
          _script.text.trim().isNotEmpty ||
          _productName.text.trim().isNotEmpty ||
          _dishes.isNotEmpty ||
          (_pending['asset_ids'] as List<String>? ?? task.assets).isNotEmpty ||
          task.referenceExampleId != null;
      final save = await showAppDialog<bool>(
        context,
        (dialog) => AppDialogFrame(
          title: _text('draftExit.title'),
          body: Text(_text(canSave ? 'draftExit.body' : 'draftExit.empty')),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(dialog),
              child: Text(_text('draftExit.continueEditing')),
            ),
            OutlinedButton(
              key: const Key('production-discard-draft'),
              onPressed: () => Navigator.pop(dialog, false),
              child: Text(
                _text('draftExit.discard'),
                style: TextStyle(color: dialog.tokens.dangerInk),
              ),
            ),
            FilledButton(
              key: const Key('production-save-draft'),
              onPressed: canSave ? () => Navigator.pop(dialog, true) : null,
              child: Text(_text('saveDraft')),
            ),
          ],
        ),
      );
      if (!mounted || save == null) return;
      setState(() => _busy = true);
      if (save) {
        if (!await _flush() || !mounted) return;
        await _ensureDraft();
      } else {
        await _saving;
      }
      if (!mounted) return;
      final latest = _task!;
      if (_draftAttached && latest.sessionId.isNotEmpty) {
        await _api.decideDraft(latest, _draftToken, save: save);
      }
      if (mounted) _leave(home: home);
    } catch (error) {
      if (mounted) _notify(error);
    } finally {
      _confirmingExit = false;
      if (mounted && !_leaving) {
        setState(() => _busy = false);
        _scheduleSave();
      }
    }
  }

  Future<void> _advanced() async {
    if (_busy || _inAgent) return;
    _inAgent = true;
    try {
      if (!await _flush() || !mounted) return;
      final before = await _ensureDraft();
      if (!mounted) return;
      if (_draftAttached) {
        await _api.decideDraft(before, _draftToken, save: true);
      }
      _draftAttached = false;
      _newDraft = false;
      if (!mounted) return;
      if (_advancedUpdated) setState(() => _advancedUpdated = false);
      await context.push(Paths.lightProductionAgent(before.sessionId));
      if (!mounted) return;
      // Any request started before leaving chat may still contain the old result.
      _snapshot++;
      await _refreshing;
      if (!mounted) return;
      _beforeAdvanced = before;
      await _refresh(alert: true);
    } catch (error) {
      if (mounted) _notify(error);
    } finally {
      _inAgent = false;
    }
  }

  Future<void> _importDishes({bool images = false}) => _perform(() async {
    _menuRequest = null;
    final revision = _task!;
    final merged = await showAppSheet<List<ProductionDish>>(
      context,
      (_) => DishImportSheet(
        showImages: images,
        replaceSame: () => _replaceSameDishes(_task!),
        settings: (refresh) => _settingsBar(
          _task!,
          onTap: () async {
            await _openSettings();
            refresh();
          },
        ),
        existing: revision.dishes,
        hasMaterials: revision.assets.isNotEmpty && revision.assets.length <= 3,
        recognize: _recognizeDishes,
        retry: _retryRecognition,
        modelLabel: () => _chatSettingValue(_task!),
        resultLabel: (result) =>
            _chatModelLabel(result.model, result.source, overrideTier: null),
      ),
    );
    if (merged == null || !mounted || !await _flush() || !mounted) return;
    final saved = await _ensureDraft();
    _receive(
      await _edit(saved, {
        'dishes': merged.map((dish) => dish.toJson()).toList(),
      }),
    );
  });

  Future<ProductionDishRecognition?> _recognizeDishes(
    DishImageSource source,
  ) async {
    if (!await _flush() || !mounted) return null;
    final revision = await _ensureDraft();
    if (!mounted) return null;
    if (!revision.chatVisionSupported) {
      throw ApiError(
        status: 422,
        code: 'LIGHT_CHAT_MODEL_VISION_REQUIRED',
        message: _text('dishImport.visionRequired'),
      );
    }
    const limit = 3;
    List<String>? assets;
    if (source == DishImageSource.materials) {
      assets = revision.assets;
    } else if (source == DishImageSource.library) {
      assets = await showAppSheet<List<String>>(
        context,
        (_) => const ProductionLibrary(
          imagesOnly: true,
          selected: [],
          limit: limit,
        ),
      );
    } else {
      final files = await ref
          .read(lightPhotoPickerProvider)
          .pick(camera: false, limit: limit);
      if (files.isEmpty || !mounted) return null;
      final api = ref.read(lightApiProvider);
      final saved = revision.sessionId.isEmpty
          ? await _ensureDraft()
          : revision;
      if (!mounted) return null;
      assets = [];
      for (final file in files) {
        final length = await file.length();
        if (length > 10 * 1024 * 1024) {
          throw ApiError(
            status: 422,
            code: 'LIGHT_MENU_IMPORT_IMAGE',
            message: _text('dishImport.photoHint'),
          );
        }
        final id = await api.uploadStream(
          name: file.name,
          mime:
              file.mimeType ??
              (file.name.toLowerCase().endsWith('.png')
                  ? 'image/png'
                  : 'image/jpeg'),
          length: length,
          stream: file.openRead,
          sessionId: saved.sessionId,
        );
        assets.add(id);
      }
    }
    if (assets == null || assets.isEmpty || !mounted) return null;
    if (assets.length > limit) throw StateError(_text('dishImport.photoHint'));
    final id = productionRequestId();
    _menuRequest = (assets: assets, id: id);
    return _api.recognizeDishes(revision, assets, requestId: id);
  }

  Future<ProductionDishRecognition?> _retryRecognition() async {
    final pending = _menuRequest;
    if (pending == null || !await _flush() || !mounted) return null;
    return _api.recognizeDishes(_task!, pending.assets, requestId: pending.id);
  }

  Widget _dishImportButton() => Align(
    alignment: AlignmentDirectional.centerEnd,
    child: OutlinedButton.icon(
      key: const Key('production-dish-import'),
      onPressed: _busy || _task!.working ? null : _importDishes,
      icon: const Icon(Icons.playlist_add_outlined),
      label: Text(_text('dishImport.title')),
    ),
  );

  Future<void> _library() => _perform(() async {
    final selected = await showAppSheet<List<String>>(
      context,
      (_) =>
          ProductionLibrary(imagesOnly: _imagesOnly, selected: _task!.assets),
    );
    if (selected != null && mounted && !listEquals(selected, _task!.assets)) {
      final task = await _ensureDraft();
      if (mounted) _receive(await _edit(task, {'asset_ids': selected}));
    }
  });

  Future<void> _pick({required bool camera}) => _perform(() async {
    final picker = ref.read(lightPhotoPickerProvider);
    final limit = 10 - _task!.assets.length;
    if (limit <= 0) return;
    final List<XFile> files;
    if (camera && !_imagesOnly) {
      final video = await showAppSheet<bool>(
        context,
        (context) => AppDialogFrame(
          sheet: true,
          title: _text('camera'),
          body: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              ListTile(
                leading: const Icon(Icons.photo_camera_outlined),
                title: Text(_i18n.t('light:production.takePhoto')),
                onTap: () => Navigator.pop(context, false),
              ),
              ListTile(
                leading: const Icon(Icons.videocam_outlined),
                title: Text(_i18n.t('light:production.takeVideo')),
                onTap: () => Navigator.pop(context, true),
              ),
            ],
          ),
        ),
      );
      if (video == null || !mounted) return;
      if (video) {
        final clip = await ImagePicker().pickVideo(source: ImageSource.camera);
        files = [?clip];
      } else {
        files = await picker.pick(camera: true, limit: 1);
      }
    } else {
      files = _imagesOnly
          ? await picker.pick(camera: camera, limit: limit)
          : await picker.pickMedia(limit: limit);
    }
    if (files.isNotEmpty && mounted) await _upload(files);
  });

  Future<void> _upload(List<XFile> files) async {
    final ids = [..._task!.assets];
    final api = ref.read(lightApiProvider);
    setState(() => _uploadProgress = 0);
    try {
      for (final (index, file) in files.indexed) {
        final length = await file.length();
        if (length > lightMaxClipBytes) {
          if (mounted) {
            ref
                .read(toastProvider.notifier)
                .error(_i18n.t('light:production.fileTooLarge'));
          }
          continue;
        }
        final name = file.name.toLowerCase();
        final mime =
            file.mimeType ??
            (lightIsVideo(file)
                ? (name.endsWith('.mov') ? 'video/quicktime' : 'video/mp4')
                : name.endsWith('.png')
                ? 'image/png'
                : name.endsWith('.heic')
                ? 'image/heic'
                : 'image/jpeg');
        final task = await _ensureDraft();
        if (!mounted) return;
        final id = await api.uploadStream(
          name: file.name,
          mime: mime,
          length: length,
          stream: file.openRead,
          sessionId: task.sessionId,
          onProgress: (fraction) {
            if (mounted) {
              setState(
                () => _uploadProgress = (index + fraction) / files.length,
              );
            }
          },
        );
        ids.add(id);
      }
    } finally {
      if (mounted) {
        setState(() => _uploadProgress = null);
        if (ids.length != _task!.assets.length) {
          _stage('asset_ids', ids);
          await _flush();
        }
      }
    }
  }

  Future<void> _saveOutput() => _perform(() async {
    final file = _task!.output!;
    await saveAssetToDevice(
      ref.read,
      assetId: file.id,
      name: file.name,
      mimeType: file.mime,
      target: AssetSaveTarget.album,
    );
  });

  String _text(String key, {Map<String, Object?>? vars}) =>
      _i18n.t('light:production.$key', vars: vars);

  @override
  Widget build(BuildContext context) {
    ref.watch(i18nProvider);
    final task = _task;
    final productName = task?.productName.trim() ?? '';
    final title = task?.kind == ProductionKind.video && productName.isNotEmpty
        ? productName
        : task?.kind.label(_i18n) ?? _text('history');
    final t = context.tokens;
    final rtl = Directionality.of(context) == TextDirection.rtl;
    final width = MediaQuery.sizeOf(context).width;
    final guardEdge =
        _asksBeforeExit && defaultTargetPlatform == TargetPlatform.iOS;
    return PopScope(
      canPop: _leaving || (!_busy && !_asksBeforeExit && _pending.isEmpty),
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop) unawaited(_back());
      },
      child: Listener(
        onPointerDown: guardEdge
            ? (event) {
                final edge = rtl
                    ? event.position.dx >= width - 24
                    : event.position.dx <= 24;
                if (edge) _edgeBack = (event.pointer, event.position);
              }
            : null,
        onPointerCancel: (_) => _edgeBack = null,
        onPointerUp: guardEdge
            ? (event) {
                final start = _edgeBack;
                _edgeBack = null;
                if (start == null || start.$1 != event.pointer) return;
                final delta = event.position - start.$2;
                final inward = rtl ? -delta.dx : delta.dx;
                if (inward > 64 && inward > 2 * delta.dy.abs()) {
                  unawaited(_back());
                }
              }
            : null,
        child: Scaffold(
          backgroundColor: t.bg,
          appBar: AppBar(
            backgroundColor: t.bg,
            surfaceTintColor: Colors.transparent,
            titleSpacing: 0,
            centerTitle: false,
            leading: BackButton(
              key: const Key('production-back'),
              onPressed: _busy ? null : _back,
            ),
            title: Text(
              title,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 18, fontWeight: FontWeight.w700),
            ),
            actions: [
              if (_asksBeforeExit)
                IconButton(
                  key: const Key('production-return-home'),
                  tooltip: _text('draftExit.home'),
                  onPressed: _busy ? null : () => _back(home: true),
                  icon: const Icon(Icons.home_outlined, size: 20),
                ),
              if (task != null)
                TextButton(
                  key: const Key('production-advanced'),
                  onPressed: _busy ? null : _advanced,
                  child: Text(
                    _text('advanced'),
                    style: TextStyle(color: t.n800),
                  ),
                ),
            ],
          ),
          body: SafeArea(
            top: false,
            child: task == null
                ? ProductionLoading(error: _error, onRetry: _refresh)
                : Column(
                    children: [
                      if (_advancedUpdated)
                        Align(
                          alignment: Alignment.centerLeft,
                          child: Padding(
                            padding: const EdgeInsets.symmetric(horizontal: 16),
                            child: Chip(
                              avatar: const Icon(
                                Icons.check_circle_outline,
                                size: 16,
                              ),
                              label: Text(_text('updatedFromChat')),
                            ),
                          ),
                        ),
                      Expanded(
                        child: switch (task.status) {
                          'working' || 'completed'
                              when task.shotWorkspace != null =>
                            ProductionShotList(
                              task: task,
                              onEdit: task.working ? null : _shotDetail,
                              onHistory: _versionHistory,
                              onCompose: _confirmAssembly,
                            ),
                          'working' => ProductionProgress(task: task),
                          'completed' when task.output != null =>
                            ProductionResult(task: task),
                          'review' ||
                          'blocked' ||
                          'failed' => ProductionDecision(task: task),
                          _ => _form(task),
                        },
                      ),
                      if (task.status != 'working')
                        Padding(
                          padding: const EdgeInsets.fromLTRB(16, 8, 16, 8),
                          child: Column(
                            mainAxisSize: MainAxisSize.min,
                            crossAxisAlignment: CrossAxisAlignment.stretch,
                            children: [
                              if (task.status == 'draft' &&
                                  !(task.templateFirst &&
                                      task.page == 'style')) ...[
                                _settingsBar(task),
                                const SizedBox(height: 5),
                              ],
                              _footer(task),
                            ],
                          ),
                        ),
                    ],
                  ),
          ),
        ),
      ),
    );
  }

  Widget _form(LightProduction task) => ListView(
    key: ValueKey(task.page),
    padding: const EdgeInsets.fromLTRB(16, 10, 16, 20),
    keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
    children: [
      if (task.templateFirst ? task.page != 'style' : task.page != 'materials')
        Align(
          alignment: AlignmentDirectional.centerStart,
          child: TextButton(
            onPressed: _busy
                ? null
                : () => _perform(
                    () => _goTo(
                      task.templateFirst
                          ? (task.page == 'review' ? 'materials' : 'style')
                          : (task.page == 'review' ? 'style' : 'materials'),
                    ),
                  ),
            child: Text(_text('draftExit.previousStep')),
          ),
        ),
      switch (task.page) {
        'style' => Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            ProductionHeading(
              _text('style.${task.kind.id}'),
              description: _text('styleBody.${task.kind.id}'),
            ),
            const SizedBox(height: 24),
            if (task.templateTrial)
              ProductionTag(text: task.referenceTitleFor(_i18n.language))
            else
              ProductionExamples(
                task: task,
                enabled: !_busy,
                onChoose: _chooseExample,
              ),
            if (task.kind == ProductionKind.footage &&
                !task.templateTrial &&
                task.referenceExampleId == null)
              ProductionTemplates(
                task: task,
                selected: task.referenceExampleId == null
                    ? _pending['template'] as String? ?? task.template
                    : null,
                onChoose: (value) async {
                  if (_busy) return;
                  if (!task.supportsVideoTiers(value)) {
                    _pending.remove('video_tier');
                    _pending.remove('video_resolution');
                  }
                  if (task.referenceExampleId == null) {
                    _stage('template', value);
                    return;
                  }
                  await _perform(() async {
                    _receive(
                      await _edit(_task!, {
                        'template': value,
                        'reference_example_id': '',
                      }),
                    );
                  });
                },
              ),
            if (task.kind == ProductionKind.footage) _promotion(task),
          ],
        ),
        'review' => _review(task),
        _ => _materials(task),
      },
      if (_error != null) ...[
        const SizedBox(height: 10),
        Text(
          productionErrorText(_i18n, _error!),
          style: TextStyle(color: context.tokens.dangerInk),
        ),
        TextButton(
          onPressed: _busy ? null : _flush,
          child: Text(_text('saveDraft')),
        ),
      ],
    ],
  );

  Widget _materials(LightProduction task) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      ProductionHeading(
        _text('materials.${task.kind.id}'),
        description: _text('materialsBody.${task.kind.id}'),
      ),
      if (task.templateFirst && task.referenceExampleId != null)
        Padding(
          padding: const EdgeInsets.only(top: 12),
          child: ProductionExampleSummary(
            task: task,
            onChange: _busy ? null : () => _perform(() => _goTo('style')),
          ),
        ),
      if (task.brief.isNotEmpty && task.kind != ProductionKind.poster) ...[
        const SizedBox(height: 12),
        Text(task.brief),
      ],
      const SizedBox(height: 18),
      if (task.kind == ProductionKind.poster) ...[
        _posterFields(),
        const SizedBox(height: 20),
        Text(
          _text('poster.referenceMaterials'),
          style: Theme.of(
            context,
          ).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700),
        ),
      ] else
        _shopField(),
      if (task.kind == ProductionKind.menu) ...[
        const SizedBox(height: 14),
        _dishImportButton(),
        ProductionDishes(
          dishes: _dishes,
          onChange: (dishes) =>
              _stage('dishes', dishes.map((dish) => dish.toJson()).toList()),
        ),
        const SizedBox(height: 20),
        Text(
          _text('fromPhotos'),
          style: Theme.of(
            context,
          ).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700),
        ),
      ],
      const SizedBox(height: 14),
      if (!task.kind.imagesOnly && task.materials.isEmpty)
        _videoMaterialSources(task.kind)
      else
        Row(
          children: [
            _source(
              'upload',
              Icons.add_photo_alternate_outlined,
              () => _pick(camera: false),
              stacked: task.kind.imagesOnly,
            ),
            const SizedBox(width: 8),
            _source(
              'library',
              Icons.photo_library_outlined,
              _library,
              stacked: task.kind.imagesOnly,
            ),
            const SizedBox(width: 8),
            _source(
              task.kind.imagesOnly ? 'takePhoto' : 'camera',
              Icons.photo_camera_outlined,
              () => _pick(camera: true),
              stacked: task.kind.imagesOnly,
            ),
          ],
        ),
      const SizedBox(height: 16),
      if (_uploadProgress case final fraction?) ...[
        LinearProgressIndicator(value: fraction),
        const SizedBox(height: 8),
      ],
      if (task.materials.isNotEmpty)
        ProductionSelectionGrid(
          materials: task.materials,
          onRemove: _busy
              ? null
              : (item) => _perform(
                  () async => _receive(
                    await _edit(_task!, {
                      'asset_ids': _task!.assets
                          .where((id) => id != item.id)
                          .toList(),
                    }),
                  ),
                ),
        ),
      if (task.assets.length != task.materials.length)
        TextButton(
          onPressed: _busy
              ? null
              : () => _perform(
                  () async => _receive(
                    await _edit(_task!, {
                      'asset_ids': task.materials.map((m) => m.id).toList(),
                    }),
                  ),
                ),
          child: Text(_text('removeMissing')),
        ),
      if (task.materials.isNotEmpty) ...[
        const SizedBox(height: 12),
        Text(_text('selected', vars: {'count': task.materials.length})),
      ],
    ],
  );

  Widget _shopField({bool signature = false}) => TextField(
    key: const Key('production-shop'),
    controller: _shop,
    maxLength: 80,
    enabled: !_busy,
    textInputAction: TextInputAction.done,
    onChanged: (value) => _stage('shop', value),
    decoration: InputDecoration(
      labelText: _text(signature ? 'poster.signature' : 'shop'),
      counterText: '',
    ),
  );

  Widget _posterFields({bool review = false}) => Card(
    margin: EdgeInsets.zero,
    child: Padding(
      padding: const EdgeInsets.fromLTRB(14, 4, 14, 12),
      child: Column(
        children: [
          if (!review) _shopField(),
          TextField(
            key: const Key('production-poster-title'),
            controller: _posterTitle,
            maxLength: 120,
            enabled: !_busy,
            textInputAction: TextInputAction.next,
            onChanged: (value) => _stage('poster_title', value),
            decoration: InputDecoration(
              labelText: _text(review ? 'poster.headline' : 'poster.subject'),
              counterText: '',
            ),
          ),
          if (review)
            TextField(
              key: const Key('production-poster-subtitle'),
              controller: _posterSubtitle,
              maxLength: 240,
              enabled: !_busy,
              textInputAction: TextInputAction.next,
              onChanged: (value) => _stage('poster_subtitle', value),
              decoration: InputDecoration(
                labelText: _text('poster.subtitle'),
                counterText: '',
              ),
            ),
          TextField(
            key: const Key('production-poster-copy'),
            controller: _script,
            maxLength: 2400,
            minLines: 2,
            maxLines: 5,
            enabled: !_busy,
            onChanged: (value) => _stage('script', value),
            decoration: InputDecoration(
              labelText: _text(review ? 'poster.sellingPoints' : 'poster.copy'),
              hintText: review ? null : _text('poster.factsHint'),
              counterText: '',
            ),
          ),
          if (review) _shopField(signature: true),
        ],
      ),
    ),
  );

  bool _hasVideoTemplate(LightProduction task) =>
      task.template.isNotEmpty || task.referenceExampleId != null;

  ProductionVideoTier? _selectedVideoTier(LightProduction task) =>
      ProductionVideoTier.fromId(_pending['video_tier']) ??
      task.videoTier ??
      (task.productVideo ? null : task.availableVideoTiers.firstOrNull);

  bool _replaceSameDishes(LightProduction task) =>
      _pending['replace_same_dishes'] as bool? ?? task.replaceSameDishes;

  String _chatSettingValue(LightProduction task) {
    final raw = _pending['chat_model'] as String?;
    if (raw != null) {
      return _chatModelLabel(
        raw.isEmpty ? task.chatModel : raw,
        raw.isEmpty ? 'user' : 'current',
      );
    }
    final pending = _pending['chat_tier'] as String?;
    final tier = pending == 'inherit'
        ? task.chatTier
        : pending ?? task.chatTier;
    final source = pending == 'inherit'
        ? 'user'
        : pending != null
        ? 'current'
        : task.chatModelSource;
    return _chatModelLabel(task.chatModel, source, overrideTier: tier);
  }

  String _chatModelLabel(
    String? model,
    String? source, {
    String? overrideTier,
  }) {
    final config = ref.read(appConfigProvider).valueOrNull;
    final tier =
        overrideTier ??
        config?.modelTiers.chat
            .where((row) => row.model == model)
            .firstOrNull
            ?.tier;
    final label = tier == null
        ? config?.byId(model ?? '')?.name ?? model ?? ''
        : tierLabel(_i18n, 'chat', tier);
    final sourceLabel = _text(switch (source) {
      'current' => 'settingControls.currentChatModel',
      'platform' => 'settingControls.platformChatDefault',
      _ => 'settingControls.followChatDefault',
    });
    return label.isEmpty ? sourceLabel : '$label · $sourceLabel';
  }

  Widget _settingsBar(LightProduction task, {VoidCallback? onTap}) {
    final selected = _selectedVideoTier(task);
    final video = task.productVideo
        ? productionVideoLabel(
            _i18n,
            task.videoTierOptions,
            selected,
            _pending['video_resolution'] as String? ?? task.videoResolution,
          )
        : selected?.label(_i18n);
    final chat = _pending['chat_tier'] as String? ?? task.chatTier;
    final language =
        _pending['output_language'] as String? ?? task.outputLanguage;
    final effects =
        _pending['creative_effects'] as bool? ?? task.creativeEffects;
    final summary = <String>[
      if (task.kind == ProductionKind.video) ...[
        productionDurationLabel(
          _i18n,
          _pending['video_duration'] as int? ?? task.videoDuration,
          hasTemplate: _hasVideoTemplate(task),
          templateDuration: task.templateDuration,
          showCustom: _hasVideoTemplate(task),
        ),
        ?task.templateAspectRatio,
        if (task.templateRequiresOriginal)
          _text('settingControls.sourceRequired'),
        ?video,
        if (task.supportsMusic)
          (ProductionMusic.fromId(_pending['music_style']) ?? task.music).label(
            _i18n,
          ),
        _text(
          (_pending['perfect_film'] as bool? ?? task.perfectFilm)
              ? 'settingControls.perfectOn'
              : 'settingControls.perfectOff',
        ),
      ],
      if (task.kind == ProductionKind.footage) ...[
        _text(
          (_pending['keep_original'] as bool? ?? task.keepOriginal)
              ? 'keepOriginal'
              : 'settingControls.originalOff',
        ),
        if (_redoNarration(task)) _text('settingControls.replaceNarration'),
        _text(
          effects ? 'settingControls.effectsOn' : 'settingControls.effectsOff',
        ),
        if (effects && video != null) video,
      ],
      _text(
        'settingControls.languageSummary',
        vars: {
          'language': language.isEmpty ? _text('renderOptions.auto') : language,
        },
      ),
      if (chat != null || task.chatModel != null)
        _text(
          'settingControls.textSummary',
          vars: {'tier': _chatSettingValue(task)},
        ),
      if (task.kind == ProductionKind.menu)
        _text(
          _replaceSameDishes(task)
              ? 'settingControls.replaceDishes'
              : 'settingControls.keepDishes',
        ),
      if (task.kind == ProductionKind.poster)
        _text('settingControls.reviewCopy'),
    ];
    return ProductionSettingsBar(
      title: _text('settings'),
      summary: summary.join(' · '),
      onTap: onTap ?? (_busy ? null : _openSettings),
    );
  }

  Future<void> _openSettings() async {
    FocusManager.instance.primaryFocus?.unfocus();
    await showAppSheet<void>(
      context,
      (sheet) => Consumer(
        builder: (context, settingsRef, _) {
          final config = settingsRef.watch(appConfigProvider).valueOrNull;
          return StatefulBuilder(
            builder: (_, rebuild) => AppDialogFrame(
              sheet: true,
              title: _text('settings'),
              body: _settingsContents(
                _task!,
                sheet,
                config,
                () => rebuild(() {}),
              ),
              actions: [
                SizedBox(
                  width: double.infinity,
                  child: FilledButton(
                    key: const Key('production-settings-done'),
                    onPressed: () => Navigator.pop(sheet),
                    child: Text(_text('settingControls.done')),
                  ),
                ),
              ],
            ),
          );
        },
      ),
    );
  }

  Widget _settingsContents(
    LightProduction task,
    BuildContext sheet,
    AppConfig? config,
    VoidCallback redraw,
  ) {
    void change(
      String key,
      Object? value, {
      Map<String, Object?> also = const {},
    }) {
      if (!mounted || !sheet.mounted) return;
      _stage(key, value, also: also);
      redraw();
    }

    final chat = config?.modelTiers.productChat == true
        ? config!.modelTiers.chat
        : null;
    final current = _pending['chat_tier'] as String? ?? task.chatTier;
    final isVideo = task.kind == ProductionKind.video;
    final isFootage = task.kind == ProductionKind.footage;
    final effects =
        _pending['creative_effects'] as bool? ?? task.creativeEffects;
    final selected = _selectedVideoTier(task);
    final music = ProductionMusic.fromId(_pending['music_style']) ?? task.music;
    final voice = _pending['voice_id'] as String? ?? task.voiceId;
    final voices = isFootage && voice.startsWith('voice:')
        ? ref.read(productionVoicesProvider).valueOrNull
        : null;
    final items = <Widget>[
      if (isVideo)
        ProductionDurationPicker(
          i18n: _i18n,
          seconds: _pending['video_duration'] as int? ?? task.videoDuration,
          hasTemplate: _hasVideoTemplate(task),
          templateDuration: task.templateDuration,
          locked: task.templateDurationLocked,
          onChanged: (value) => change('video_duration', value),
        ),
      if (isFootage) ...[
        SwitchListTile.adaptive(
          key: const Key('production-keep-original'),
          title: Text(_text('keepOriginal')),
          value: _pending['keep_original'] as bool? ?? task.keepOriginal,
          onChanged: (value) => change('keep_original', value),
        ),
        if (task.assets.isNotEmpty)
          SourceSpeechSettings(
            task: task,
            enabled: true,
            redo: _redoNarration(task),
            onChange: (value) => change('redo_narration', value),
          ),
        if (_redoNarration(task))
          ProductionSettingRow(
            key: const Key('production-voice-settings'),
            icon: Icons.graphic_eq,
            label: voiceText(_i18n, 'settings'),
            value: voiceLabel(
              _i18n,
              voice,
              name: savedVoiceName(voices, voice),
            ),
            onTap: () async {
              final choice = await chooseProductionVoice(
                sheet,
                voice,
                allowNone: true,
              );
              if (choice != null) change('voice_id', choice);
            },
          ),
        SwitchListTile.adaptive(
          key: const Key('production-creative-effects'),
          title: Text(_text('creativeEffects')),
          subtitle: Text(_text('creativeEffectsHint')),
          value: effects,
          onChanged: (value) => change('creative_effects', value),
        ),
      ],
      if ((isVideo || (isFootage && effects)) &&
          task.availableVideoTiers.isNotEmpty &&
          (isFootage || task.supportsVideoTiers(task.template)))
        ProductionTierPicker(
          selected: selected,
          available: task.availableVideoTiers,
          options: task.videoTierOptions,
          selectedResolution:
              _pending['video_resolution'] as String? ?? task.videoResolution,
          forInsert: isFootage,
          onChoose: (tier) => change('video_tier', tier.name),
          onChooseProduct: (tier, resolution) => change(
            'video_tier',
            tier.name,
            also: {'video_resolution': resolution},
          ),
        ),
      ProductionLanguageButton(
        language: _pending['output_language'] as String? ?? task.outputLanguage,
        i18n: _i18n,
        onChanged: (value) => change('output_language', value),
      ),
      if (task.supportsMusic)
        ProductionSettingRow(
          key: const Key('production-music-settings'),
          icon: Icons.music_note_rounded,
          label: _text('music.title'),
          value: music.label(_i18n),
          onTap: () async {
            final choice = await chooseProductionMusic(sheet, _i18n, music);
            if (choice != null && choice != music) {
              change('music_style', choice.name);
            }
          },
        ),
      if (chat?.isNotEmpty == true || config?.models.isNotEmpty == true)
        ProductionSettingRow(
          key: const Key('production-chat-tier-picker'),
          icon: Icons.text_fields_rounded,
          label: _text('settingControls.textTier'),
          value: _chatSettingValue(task),
          onTap: () async {
            if (chat == null || chat.isEmpty) {
              final choice = await showAppSheet<String>(
                sheet,
                (dialog) => AppDialogFrame(
                  sheet: true,
                  title: _text('settingControls.textTier'),
                  body: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      ListTile(
                        title: Text(_text('settingControls.followChatDefault')),
                        onTap: () => Navigator.pop(dialog, ''),
                      ),
                      for (final model in config!.models)
                        ListTile(
                          title: Text(model.name),
                          subtitle: Text(
                            _text(
                              model.vision
                                  ? 'settingControls.modelReadImages'
                                  : 'settingControls.modelTextOnly',
                            ),
                          ),
                          onTap: () => Navigator.pop(dialog, model.id),
                        ),
                    ],
                  ),
                ),
              );
              if (choice != null) change('chat_model', choice);
              return;
            }
            final choice = await chooseProductChatTier(
              sheet,
              _i18n,
              chat,
              task.chatModelSource == 'current' ||
                      _pending.containsKey('chat_tier')
                  ? current
                  : 'inherit',
              onInherit: () => change('chat_tier', 'inherit'),
            );
            if (choice != null) {
              change('chat_tier', choice.tier);
            }
          },
        ),
      if (isVideo)
        ProductionFilmSetting(
          enabled: _pending['perfect_film'] as bool? ?? task.perfectFilm,
          i18n: _i18n,
          onChanged: (value) => change('perfect_film', value),
        ),
      if (task.kind == ProductionKind.menu)
        SwitchListTile.adaptive(
          key: const Key('production-replace-dishes'),
          title: Text(_text('settingControls.replaceDishes')),
          subtitle: Text(_text('settingControls.keepDishes')),
          value:
              _pending['replace_same_dishes'] as bool? ??
              task.replaceSameDishes,
          onChanged: (value) => change('replace_same_dishes', value),
        ),
      if (task.kind == ProductionKind.poster)
        ListTile(
          title: Text(_text('settingControls.aiCopy')),
          trailing: Text(_text('settingControls.reviewCopy')),
        ),
    ];
    final t = sheet.tokens;
    return Card(
      margin: EdgeInsets.zero,
      color: t.bg,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(14),
        side: BorderSide(color: t.hair),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          for (var i = 0; i < items.length; i++) ...[
            if (i > 0)
              Divider(height: 1, color: t.hair, indent: 12, endIndent: 12),
            items[i],
          ],
        ],
      ),
    );
  }

  Widget _videoMaterialSources(ProductionKind kind) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      _materialSourceCard(
        'upload',
        kind == ProductionKind.footage
            ? Icons.video_library_outlined
            : Icons.add_photo_alternate_outlined,
        () => _pick(camera: false),
        featured: true,
        detail: kind == ProductionKind.footage
            ? _text('materialSource.footageUpload')
            : null,
      ),
      const SizedBox(height: 10),
      Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Expanded(
            child: _materialSourceCard(
              'library',
              Icons.photo_library_outlined,
              _library,
            ),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: _materialSourceCard(
              'camera',
              Icons.photo_camera_outlined,
              () => _pick(camera: true),
            ),
          ),
        ],
      ),
    ],
  );

  Widget _materialSourceCard(
    String method,
    IconData icon,
    VoidCallback tap, {
    bool featured = false,
    String? detail,
  }) {
    final t = context.tokens;
    final label = Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          _text(method),
          style: Theme.of(context).textTheme.titleSmall?.copyWith(
            fontWeight: FontWeight.w700,
            color: t.ink,
          ),
        ),
        const SizedBox(height: 4),
        Text(
          detail ?? _text('materialSource.$method'),
          style: Theme.of(
            context,
          ).textTheme.bodySmall?.copyWith(color: t.n800, height: 1.35),
        ),
      ],
    );
    return OutlinedButton(
      key: Key('production-source-$method'),
      onPressed: _busy ? null : tap,
      style: OutlinedButton.styleFrom(
        alignment: Alignment.centerLeft,
        backgroundColor: featured ? t.surface : t.card,
        minimumSize: Size(0, featured ? 102 : 112),
        padding: const EdgeInsets.all(16),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
      ),
      child: featured
          ? Row(
              children: [
                DecoratedBox(
                  decoration: BoxDecoration(
                    color: t.card,
                    borderRadius: BorderRadius.circular(12),
                  ),
                  child: Padding(
                    padding: const EdgeInsets.all(10),
                    child: Icon(icon, size: 24, color: t.a700),
                  ),
                ),
                const SizedBox(width: 13),
                Expanded(child: label),
                const SizedBox(width: 6),
                Icon(Icons.add, size: 21, color: t.ink),
              ],
            )
          : Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Icon(icon, size: 21, color: t.a700),
                const SizedBox(height: 9),
                label,
              ],
            ),
    );
  }

  Widget _source(
    String key,
    IconData icon,
    VoidCallback tap, {
    bool stacked = false,
  }) => Expanded(
    child: OutlinedButton(
      key: Key('production-source-$key'),
      onPressed: _busy ? null : tap,
      style: OutlinedButton.styleFrom(
        padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 10),
        backgroundColor: context.tokens.card,
        minimumSize: Size(44, stacked ? 72 : 48),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(13)),
      ),
      child: stacked
          ? Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                Icon(icon, size: 23),
                const SizedBox(height: 5),
                Text(_text(key), textAlign: TextAlign.center),
              ],
            )
          : Wrap(
              alignment: WrapAlignment.center,
              crossAxisAlignment: WrapCrossAlignment.center,
              spacing: 5,
              children: [
                Icon(icon, size: 17),
                Text(_text(key), textAlign: TextAlign.center),
              ],
            ),
    ),
  );

  Widget _promotion(LightProduction task) => ProductionPromotion(
    brief:
        _pending['promotion_brief'] as Map<String, String>? ??
        task.promotionBrief,
    enabled: !_busy,
    onChanged: (brief) => _stage('promotion_brief', brief),
  );

  Widget _review(LightProduction task) {
    if (task.kind == ProductionKind.poster) {
      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          ProductionHeading(_text('review.poster')),
          const SizedBox(height: 12),
          if (task.referenceExampleId != null) ...[
            ProductionExampleSummary(
              task: task,
              onChange: _busy || task.templateTrial
                  ? null
                  : () => _perform(() => _goTo('style')),
            ),
            const SizedBox(height: 12),
          ],
          _posterFields(review: true),
          Align(
            alignment: AlignmentDirectional.centerEnd,
            child: TextButton.icon(
              key: const Key('production-regenerate-poster-copy'),
              onPressed: _busy ? null : () => _perform(() => _send('prepare')),
              icon: const Icon(Icons.refresh, size: 19),
              label: Text(_text('poster.regenerateCopy')),
            ),
          ),
        ],
      );
    }
    final menu = task.kind == ProductionKind.menu;
    final brandStory = task.template == productStory;
    final gallery = task.template == galleryWishes;
    final summary = [
      task.shop,
      if (task.materials.isNotEmpty)
        _text('selected', vars: {'count': task.materials.length}),
      productionStyleLabel(_i18n, task),
    ].where((value) => value.isNotEmpty).join(' · ');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        ProductionHeading(_text('review.${task.kind.id}')),
        if (summary.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 8, bottom: 12),
            child: Align(
              alignment: Alignment.centerLeft,
              child: ProductionTag(text: summary),
            ),
          ),
        if (task.materials.isNotEmpty) ...[
          ProductionMediaStrip(media: task.materials),
          const SizedBox(height: 16),
        ],
        if (gallery) ...[
          _shopField(),
          if (task.materials.length != 1 || task.materials.single.video)
            Text(_text('template.gallery_wishes.materialRequired')),
          const SizedBox(height: 8),
        ],
        if (task.kind == ProductionKind.video && !gallery) ...[
          _promotion(task),
          const SizedBox(height: 16),
        ],
        if (brandStory && task.materials.isEmpty) ...[
          Text(_text('template.product_story.materialRequired')),
          const SizedBox(height: 12),
        ],
        if (task.communityTemplate) _shopField(),
        if (brandStory ||
            gallery ||
            task.communityTemplate ||
            task.template == 'silk_road') ...[
          TextField(
            key: const Key('production-product-name'),
            controller: _productName,
            enabled: !_busy,
            maxLength: 36,
            onChanged: (value) => _stage('product_name', value),
            decoration: InputDecoration(
              labelText: _text(
                brandStory
                    ? 'template.product_story.productName'
                    : gallery || task.communityTemplate
                    ? 'template.gallery_wishes.productName'
                    : 'productName',
              ),
              hintText: brandStory
                  ? _text('template.product_story.productNameHint')
                  : task.suggestedProduct.isEmpty
                  ? _text('productNameHint')
                  : task.suggestedProduct,
              counterText: '',
            ),
          ),
        ],
        if (gallery) ...[
          const SizedBox(height: 12),
          _promotion(task),
          const SizedBox(height: 16),
        ],
        if (menu) ...[
          _dishImportButton(),
          ProductionDishes(
            dishes: _dishes,
            onChange: (dishes) =>
                _stage('dishes', dishes.map((dish) => dish.toJson()).toList()),
          ),
        ] else if (task.remake)
          ProductionRemakeCopy(
            task: task,
            controller: _script,
            enabled: !_busy,
            onChanged: (value) => _stage('reference_copy', value),
          )
        else
          ProductionCopyField(
            controller: _script,
            enabled: !_busy,
            hint: _text('scriptPlaceholder'),
            onChanged: (value) => _stage('script', value),
          ),
        if (!gallery && (!menu || task.materials.isNotEmpty)) ...[
          const SizedBox(height: 12),
          Align(
            alignment: Alignment.center,
            child: OutlinedButton.icon(
              key: const Key('production-optimize'),
              onPressed: _busy || (brandStory && task.materials.isEmpty)
                  ? null
                  : () {
                      FocusManager.instance.primaryFocus?.unfocus();
                      unawaited(
                        menu
                            ? _importDishes(images: true)
                            : _perform(() => _send('prepare')),
                      );
                    },
              icon: const Icon(Icons.refresh),
              label: Text(
                _text(
                  menu
                      ? 'recognize'
                      : brandStory
                      ? _brandStoryboardAction(task)
                      : !task.remakePrepared && _script.text.trim().isEmpty
                      ? 'draftCopy'
                      : 'optimize',
                ),
              ),
            ),
          ),
          if (task.phase == 'prepare_failed')
            Text(_text('prepareFailed'), textAlign: TextAlign.center),
        ],
        if (_hasRemakePreview(task)) ProductionRemakeScript(task.script),
        if (task.notes.isNotEmpty)
          ListTile(
            contentPadding: EdgeInsets.zero,
            onTap: _advanced,
            leading: const Icon(Icons.tune_outlined),
            trailing: const Icon(Icons.chevron_right),
            title: Text(_text('advanced')),
            subtitle: Text(
              task.notes,
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
            ),
          ),
      ],
    );
  }

  Widget _footer(LightProduction task) {
    final ready = !_busy;
    Widget primary(String label, VoidCallback? action) => ProductionPrimary(
      key: const Key('production-primary'),
      label: _text(label),
      onPressed: ready ? action : null,
    );
    Widget secondary(String label, VoidCallback action) => TextButton(
      onPressed: ready && task.shotWorkspace?.active != true ? action : null,
      child: Text(_text(label)),
    );
    return switch (task.status) {
      'completed' when task.templateTrial && task.output != null => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          primary(
            'confirmTemplateTrial',
            () => _perform(() async {
              await ref
                  .read(lightApiProvider)
                  .confirmTemplateTrial(
                    task.referenceExampleId!,
                    task.sessionId,
                    task.output!.id,
                  );
              if (mounted) context.pop();
            }),
          ),
          secondary(switch (task.kind) {
            ProductionKind.poster => 'savePoster',
            _ => task.output?.video == true ? 'saveVideo' : 'saveMenu',
          }, _saveOutput),
        ],
      ),
      'completed' => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          primary(switch (task.kind) {
            ProductionKind.poster => 'savePoster',
            _ => task.output?.video == true ? 'saveVideo' : 'saveMenu',
          }, _saveOutput),
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceEvenly,
            children: [
              secondary(
                'editResult',
                task.kind == ProductionKind.footage
                    ? _advanced
                    : () => _perform(() => _send('edit')),
              ),
              secondary(
                'another',
                () => context.pushReplacement(
                  Paths.lightProductionStart(task.kind.id),
                ),
              ),
            ],
          ),
        ],
      ),
      'review' when task.proposal != null => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          primary('apply', () => _perform(() => _send('apply'))),
          secondary('dismiss', () => _perform(() => _send('dismiss'))),
        ],
      ),
      'review' || 'blocked' => primary('advanced', _advanced),
      'failed' => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          primary(
            'retry',
            () => _perform(
              () =>
                  task.redoNarration ? _reviewNarration(task) : _send('render'),
            ),
          ),
          secondary('editDraft', () => _perform(() => _send('edit'))),
        ],
      ),
      _ => switch (task.page) {
        'materials' => primary(
          'next',
          _canMoveFromMaterials(task) ? _next : null,
        ),
        'style' when task.kind == ProductionKind.video => Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            primary(
              task.templateTrial ? 'examples.useVideoTemplate' : 'next',
              task.referenceExampleId != null ||
                      (task.templateFirst && task.templateSelected)
                  ? _next
                  : null,
            ),
            if (!task.templateTrial)
              secondary(
                task.templateFirst ? 'settingControls.withoutTemplate' : 'skip',
                _skipTemplate,
              ),
          ],
        ),
        'style' when task.kind == ProductionKind.footage => primary(
          _redoNarration(task) ? 'voice.reviewAction' : 'generate.footage_edit',
          _canRender(task) ? _next : null,
        ),
        'style' => primary(
          task.kind == ProductionKind.poster
              ? 'settingControls.draftPosterCopy'
              : 'next',
          task.referenceExampleId == null ? null : _next,
        ),
        _ => primary(
          task.requiresStoryboardPreview && !_hasRemakePreview(task)
              ? 'draftCopy'
              : 'generate.${task.kind.id}',
          _canRender(task) ? _next : null,
        ),
      },
    };
  }

  bool _hasRemakePreview(LightProduction task) =>
      task.remakePrepared &&
      !_pending.containsKey('output_language') &&
      !_pending.containsKey('reference_copy') &&
      !_pending.containsKey('product_name') &&
      !_pending.containsKey('promotion_brief');

  String _brandStoryboardAction(LightProduction task) => task.script.isEmpty
      ? 'template.product_story.draftStoryboard'
      : 'template.product_story.redraftStoryboard';

  bool _canRender(LightProduction task) => switch (task.kind) {
    ProductionKind.video when task.template == galleryWishes =>
      task.galleryWishesAvailable &&
          task.materials.length == 1 &&
          task.materials.single.mime.startsWith('image/') &&
          _shop.text.trim().isNotEmpty &&
          _productName.text.trim().isNotEmpty,
    ProductionKind.video when task.template == productStory =>
      task.materials.isNotEmpty,
    ProductionKind.video => task.remake || _script.text.trim().isNotEmpty,
    ProductionKind.footage => task.materials.isNotEmpty,
    ProductionKind.menu => _dishes.isNotEmpty,
    ProductionKind.poster =>
      task.phase != 'prepare_failed' && _posterTitle.text.trim().isNotEmpty,
  };

  bool _canMoveFromMaterials(LightProduction task) => switch (task.kind) {
    ProductionKind.menu => _dishes.isNotEmpty || task.materials.isNotEmpty,
    ProductionKind.poster => _posterTitle.text.trim().isNotEmpty,
    ProductionKind.footage => task.materials.isNotEmpty,
    ProductionKind.video
        when task.templateFirst && (task.remake || task.communityTemplate) =>
      task.materials.isNotEmpty,
    ProductionKind.video =>
      task.materials.isNotEmpty ||
          _shop.text.trim().isNotEmpty ||
          task.brief.isNotEmpty,
  };

  @override
  void dispose() {
    _autosave?.cancel();
    _poll?.cancel();
    _shop.dispose();
    _script.dispose();
    _posterTitle.dispose();
    _posterSubtitle.dispose();
    _productName.dispose();
    super.dispose();
  }
}
