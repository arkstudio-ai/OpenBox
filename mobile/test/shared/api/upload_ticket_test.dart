import 'package:bossip_mobile/features/chat/api/assistant_api.dart';
import 'package:bossip_mobile/features/first_video/api/first_video_api.dart';
import 'package:bossip_mobile/features/light/api/light_api.dart';
import 'package:bossip_mobile/features/resources/api/resources_api.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';

/// Every App upload opens a ticket, PUTs the bytes to object storage and
/// confirms. A ticket left unconfirmed holds one of the person's 50 open
/// uploads for six hours, so a failed PUT or /complete must give it back.
class _Backend {
  _Backend({this.refuseComplete = false});
  final bool refuseComplete;
  final calls = <String>[];
  final workspaces = <String?>[];

  Dio dio() => Dio(BaseOptions(baseUrl: 'https://api.invalid'))
    ..interceptors.add(
      InterceptorsWrapper(
        onRequest: (o, h) {
          calls.add('${o.method} ${o.uri.path}');
          workspaces.add(o.headers['X-Workspace-Id'] as String?);
          if (o.uri.path == '/api/assets') {
            return h.resolve(
              Response(
                requestOptions: o,
                statusCode: 200,
                data: {
                  'id': 'asset_1',
                  'putUrl': 'https://oss.invalid/put/asset_1',
                  'headers': {'Content-Type': 'image/jpeg'},
                },
              ),
            );
          }
          if (o.uri.path.endsWith('/complete') && refuseComplete) {
            return h.reject(
              DioException.badResponse(
                statusCode: 413,
                requestOptions: o,
                response: Response(
                  requestOptions: o,
                  statusCode: 413,
                  data: {
                    'detail': {
                      'code': 'STORAGE_QUOTA_EXCEEDED',
                      'used': 900,
                      'limit': 1000,
                    },
                  },
                ),
              ),
            );
          }
          h.resolve(
            Response(
              requestOptions: o,
              statusCode: 200,
              data: {'id': 'asset_1'},
            ),
          );
        },
      ),
    );
}

/// Object storage that refuses the PUT, or takes it.
Dio _storage({required bool fails}) => Dio()
  ..interceptors.add(
    InterceptorsWrapper(
      onRequest: (o, h) => fails
          ? h.reject(
              DioException.connectionError(
                requestOptions: o,
                reason: 'connection reset',
              ),
            )
          : h.resolve(Response(requestOptions: o, statusCode: 200)),
    ),
  );

typedef _Upload = Future<Object?> Function(Dio dio, Dio storage);

final _uploads = <String, _Upload>{
  'voice message': (dio, storage) => AssistantApi(dio, (
    userId: 'owner',
    workspaceId: 'ws_voice',
  ), uploader: storage).uploadVoice([1, 2, 3], 'main'),
  'resource': (dio, storage) => ResourcesApi(
    dio,
    uploader: storage,
  ).upload(name: 'a.jpg', mime: 'image/jpeg', bytes: [1, 2, 3]),
  'first-video photo': (dio, storage) => FirstVideoApi(
    dio,
    uploader: storage,
  ).uploadPhoto(name: 'a.jpg', mime: 'image/jpeg', bytes: [1, 2, 3]),
  'Light clip': (dio, storage) => LightApi(dio, uploader: storage).uploadStream(
    name: 'a.mp4',
    mime: 'video/mp4',
    length: 3,
    stream: () => Stream.value([1, 2, 3]),
  ),
};

void main() {
  for (final MapEntry(key: name, value: upload) in _uploads.entries) {
    test('a $name whose transfer failed gives its ticket back', () async {
      final backend = _Backend();
      await expectLater(
        upload(backend.dio(), _storage(fails: true)),
        throwsA(isA<DioException>()),
      );
      await pumpEventQueue();
      expect(backend.calls, ['POST /api/assets', 'DELETE /api/assets/asset_1']);
      if (name == 'voice message') {
        // The voice message's workspace, not whichever one is current.
        expect(backend.workspaces.last, 'ws_voice');
      }
    });

    test('a $name refused at /complete gives its ticket back', () async {
      final backend = _Backend(refuseComplete: true);
      await expectLater(
        upload(backend.dio(), _storage(fails: false)),
        throwsA(isA<DioException>()),
      );
      await pumpEventQueue();
      expect(backend.calls, [
        'POST /api/assets',
        'POST /api/assets/asset_1/complete',
        'DELETE /api/assets/asset_1',
      ]);
    });

    test('a $name that landed keeps its ticket', () async {
      final backend = _Backend();
      await upload(backend.dio(), _storage(fails: false));
      await pumpEventQueue();
      expect(backend.calls, [
        'POST /api/assets',
        'POST /api/assets/asset_1/complete',
      ]);
    });
  }
}
