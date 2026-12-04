part of 'content_view.dart';

enum VideoProductionStatus { working, failed, materials, delivered }

class VideoProductionResult {
  VideoProductionResult(this.id, this.order, this.status);

  final String id;
  int order;
  String? title;
  VideoProductionStatus status;
  final finals = <ArtifactGroup>[];
  final materials = <ArtifactGroup>[];
}

typedef ProductionResultsView = ({
  List<VideoProductionResult> productions,
  List<ArtifactGroup> other,
});

String? _productionField(ToolPart? tool, String key) =>
    _asText(tool?.metadata[key]) ??
    _toolInputValue(tool, key) ??
    _outputValue(_toolOutput(tool), key);

String? _productionKey(ArtifactGroup group) {
  final segmentOwner = RegExp(
    r'^video:([^:]+):segment:[^:]+$',
  ).firstMatch(group.id)?.group(1);
  final id =
      group.metadataString('production_id') ??
      (segmentOwner == 'unknown' ? null : segmentOwner);
  return id == null ? null : 'production:$id';
}

String? _standaloneJob(ArtifactGroup group) {
  final job = group.metadataString('job_id');
  return job != null &&
          group.id == 'video:$job:final' &&
          group.metadataString('segment_id') == null
      ? job
      : null;
}

Map<ArtifactGroup, Set<ArtifactGroup>> _originalVideos(
  List<ArtifactGroup> groups,
  List<ArtifactGroup> originals,
) {
  final byAsset = <String, Set<ArtifactGroup>>{};
  for (final group in originals) {
    for (final part in group.parts) {
      final id = part.assetId;
      if (id != null && id.isNotEmpty) {
        byAsset.putIfAbsent(id, () => {}).add(group);
      }
    }
  }
  final ownersByGroup = <ArtifactGroup, Set<ArtifactGroup>>{};
  for (final group in groups) {
    final shared =
        group.sourceTool?.tool == 'share_file' &&
        group.parts.any((part) => part.mimeType?.startsWith('video/') ?? false);
    if (group.artifactKind == 'video_segment' ||
        (!shared && !isFinalVideoArtifact(group))) {
      continue;
    }
    final owners = {for (final part in group.parts) ...?byAsset[part.assetId]};
    if (owners.isEmpty && shared) {
      owners.addAll(
        originals.where((owner) => _isSharedVideoCopy(group, owner)),
      );
    }
    if (owners.isNotEmpty) ownersByGroup[group] = owners;
  }
  return ownersByGroup;
}

ProductionResultsView _buildProductionResults(
  List<ArtifactGroup> groups,
  List<(ToolPart, int)> tools,
  bool streaming,
) {
  final byId = <String, VideoProductionResult>{};
  final originals = groups
      .where(
        (g) =>
            g.artifactKind == 'video_segment' ||
            (isFinalVideoArtifact(g) && _productionKey(g) != null),
      )
      .toList();
  final other = <ArtifactGroup>[];
  final ownersByGroup = _originalVideos(groups, originals);
  final standaloneKeys = <ArtifactGroup, String>{};
  final standaloneJobs = <String>{};
  for (final MapEntry(key: group, value: owners) in ownersByGroup.entries) {
    if (owners.length != 1 || _productionKey(group) != null) continue;
    final source = owners.single;
    if (_productionKey(source) != null) continue;
    final job = _standaloneJob(source);
    // Keep undelivered shots in the materials card. A proven share can
    // reserve a standalone card while a historical turn is still streaming.
    if (!isFinalVideoArtifact(group) &&
        !(job != null && _isSharedVideoCopy(group, source))) {
      continue;
    }
    standaloneKeys[source] = job == null
        ? 'standalone:${source.id}'
        : 'job:$job';
    if (job != null) standaloneJobs.add(job);
  }

  String sourceKey(ArtifactGroup group) =>
      _productionKey(group) ?? standaloneKeys[group] ?? 'legacy-materials';

  VideoProductionResult entry(String id, int order) {
    final result = byId.putIfAbsent(
      id,
      () => VideoProductionResult(
        id,
        order,
        streaming
            ? VideoProductionStatus.working
            : VideoProductionStatus.materials,
      ),
    );
    if (order < result.order) result.order = order;
    return result;
  }

  for (final (tool, order) in tools) {
    if (tool.tool != 'video_generate' && tool.tool != 'video_render') continue;
    final production = _productionField(tool, 'production_id');
    final job = _productionField(tool, 'job_id');
    final status = _productionField(tool, 'status');
    final id = production != null
        ? 'production:$production'
        : job == null
        ? null
        : standaloneJobs.contains(job)
        ? 'job:$job'
        : 'legacy-materials';
    if (id == null) continue;
    final result = entry(id, order);
    result.title ??=
        _productionField(tool, 'production_title') ??
        _toolInputValue(tool, 'title');
    if (production != null &&
        (tool.status == ToolStatus.error ||
            status == 'failed' ||
            status == 'transfer_failed')) {
      result.status = VideoProductionStatus.failed;
    } else if (tool.status == ToolStatus.running ||
        tool.status == ToolStatus.pending ||
        tool.metadata['still_running'] == true ||
        const {
          'queued',
          'in_progress',
          'submitting',
          'dispatching',
          'rendering',
        }.contains(status)) {
      result.status = VideoProductionStatus.working;
    } else if (status == 'completed' || status == 'cancelled') {
      result.status = VideoProductionStatus.materials;
    }
  }

  final knownProductions = {
    ...byId.keys,
    ...originals.map(_productionKey).whereType<String>(),
  };
  for (final group in groups) {
    final finalVideo = isFinalVideoArtifact(group);
    final segment = group.artifactKind == 'video_segment';
    final known = _productionKey(group);
    final ownerKeys = (ownersByGroup[group] ?? const <ArtifactGroup>{})
        .map(sourceKey)
        .where((key) => !finalVideo || key != 'legacy-materials')
        .toSet();
    final asset = group.parts.length == 1 ? group.parts.single.assetId : null;
    final key =
        known != null &&
            (segment || finalVideo || knownProductions.contains(known))
        ? known
        : ownerKeys.length == 1
        ? ownerKeys.single
        : segment
        ? sourceKey(group)
        : finalVideo
        ? (asset != null && asset.isNotEmpty
              ? 'video-asset:$asset'
              : 'file:${group.id}')
        : null;
    if (key == null) {
      other.add(group);
      continue;
    }
    final result = entry(key, group.order);
    if (known != null || finalVideo) result.title ??= group.label;
    (finalVideo ? result.finals : result.materials).add(group);
  }
  final productions = byId.values.toList()
    ..sort((a, b) => a.order.compareTo(b.order));
  for (final result in productions) {
    if (result.finals.isEmpty) continue;
    result.finals.sort((a, b) => a.order.compareTo(b.order));
    result.status = VideoProductionStatus.delivered;
    final delivered = <String>{};
    final distinctFinals = <ArtifactGroup>[];
    for (final group in result.finals) {
      final parts = group.parts.where((part) {
        final id = part.assetId;
        return id == null || delivered.add(id);
      }).toList();
      if (parts.isNotEmpty) distinctFinals.add(group.withParts(parts));
    }
    result.finals
      ..clear()
      ..addAll(distinctFinals);
    final remaining = <ArtifactGroup>[];
    for (final group in result.materials) {
      if (result.finals.any(
        (finalGroup) => _isSharedVideoCopy(finalGroup, group),
      )) {
        continue;
      }
      final parts = group.parts
          .where((part) => !delivered.contains(part.assetId))
          .toList();
      if (parts.isNotEmpty) remaining.add(group.withParts(parts));
    }
    result.materials
      ..clear()
      ..addAll(remaining);
  }
  return (productions: productions, other: other);
}
