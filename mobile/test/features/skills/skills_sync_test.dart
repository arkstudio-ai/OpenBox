import 'package:bossip_mobile/features/skills/api/skills_api.dart';
import 'package:dio/dio.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

/// A Dio that answers every request locally and records what was asked.
Dio _dio(List<String> calls, {bool syncFails = false}) {
  final dio = Dio(BaseOptions(baseUrl: 'http://backend.test'));
  dio.interceptors.add(
    InterceptorsWrapper(
      onRequest: (options, handler) {
        calls.add('${options.method} ${options.path}');
        if (syncFails && options.path.endsWith('/sync')) {
          handler.reject(
            DioException(requestOptions: options, error: 'no desktop'),
          );
          return;
        }
        final Object data = options.method == 'GET'
            ? <dynamic>[
                <String, dynamic>{'name': 'restored', 'source': 'container'},
              ]
            : <String, dynamic>{'restored': <String>[], 'removed': <String>[]};
        handler.resolve(Response(requestOptions: options, data: data));
      },
    ),
  );
  return dio;
}

void main() {
  test(
    'the listing syncs the desktop first, because reading no longer restores',
    () async {
      final calls = <String>[];
      final container = ProviderContainer(
        overrides: [
          skillsApiProvider.overrideWithValue(SkillsApi(_dio(calls))),
        ],
      );
      addTearDown(container.dispose);
      final skills = await container.read(installedSkillsProvider.future);
      expect(skills.map((s) => s.name), ['restored']);
      expect(calls, ['POST /api/agent/skill/sync', 'GET /api/agent/skill']);
    },
  );

  test('a failed sync still lists', () async {
    final calls = <String>[];
    final container = ProviderContainer(
      overrides: [
        skillsApiProvider.overrideWithValue(
          SkillsApi(_dio(calls, syncFails: true)),
        ),
      ],
    );
    addTearDown(container.dispose);
    final skills = await container.read(installedSkillsProvider.future);
    expect(skills.map((s) => s.name), ['restored']);
    expect(calls, ['POST /api/agent/skill/sync', 'GET /api/agent/skill']);
  });
}
