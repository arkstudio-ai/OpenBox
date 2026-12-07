import 'dart:convert';
import 'dart:io';

import 'package:bossip_mobile/shared/models/message.dart';

typedef VideoTranscript = List<Map<String, dynamic>>;

VideoTranscript _readVideoTranscript(String fileName) =>
    (jsonDecode(
              File(
                '../frontend-v2/src/features/chat/lib/__fixtures__/$fileName.json',
              ).readAsStringSync(),
            )
            as List<dynamic>)
        .cast<Map<String, dynamic>>();

VideoTranscript directVideoJson() =>
    _readVideoTranscript('direct-video-messages');

List<ChatMessage> directVideoMessages([VideoTranscript? data]) =>
    (data ?? directVideoJson()).map(ChatMessage.fromJson).toList();

List<ChatMessage> standaloneVideoMessages() => _readVideoTranscript(
  'standalone-video-messages',
).map(ChatMessage.fromJson).toList();
