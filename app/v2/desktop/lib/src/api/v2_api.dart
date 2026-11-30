import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:file_selector/file_selector.dart';

import '../models.dart';
import '../usage_models.dart';

const sageSidecarProtocol = 'sage.runtime/v2';
const sageSidecarRevision = 21;
const _maxUploadBytes = 64 * 1024 * 1024;

class SageApiException implements Exception {
  const SageApiException(
    this.message, {
    this.statusCode,
    this.code,
    this.category,
    this.metadata = const {},
  });

  final String message;
  final int? statusCode;
  final String? code;
  final String? category;
  final Map<String, Object?> metadata;

  @override
  String toString() => message;
}

class V2ApiClient {
  V2ApiClient({Uri? baseUri, HttpClient? httpClient, this.authToken})
    : baseUri = baseUri ?? Uri.parse('http://127.0.0.1:0'),
      _http = httpClient ?? _createHttpClient();

  static HttpClient _createHttpClient() => HttpClient()
    ..findProxy = (uri) {
      // Sidecar capabilities must stay on this machine, even when the shell
      // enables a proxy without setting NO_PROXY for loopback addresses.
      final host = uri.host;
      final address = InternetAddress.tryParse(host);
      if (host == 'localhost' || address?.isLoopback == true) return 'DIRECT';
      return HttpClient.findProxyFromEnvironment(uri);
    };

  Uri baseUri;
  final HttpClient _http;
  String? expectedBuildId;
  String? authToken;
  String? desktopClientId;

  static const _pluginsPath = '/api/v2/desktop-plugins';

  Stream<Map<String, Object?>> desktopPluginEvents(String client) => _ndjson(
    'GET',
    '$_pluginsPath/events?client=${Uri.encodeQueryComponent(client)}',
  );

  Future<void> acknowledgeDesktopPlugin(String client, String id) =>
      _command('$_pluginsPath/opens/$client/$id');

  Future<void> manageDesktopPlugin(String id, String action) =>
      _command('$_pluginsPath/$id/manage/$action');

  Future<Map<String, Object?>> desktopPluginDocument(
    String id,
    String digest,
  ) async => (await _json('GET', '$_pluginsPath/$id/$digest/document') as Map)
      .cast<String, Object?>();

  Future<Uint8List> desktopPluginLogo(String id, String digest) async {
    final request = await _request(
      'GET',
      baseUri.resolve('$_pluginsPath/$id/$digest/logo'),
    );
    final response = await request.close();
    if (response.statusCode != 200) {
      throw _httpError(
        response.statusCode,
        await response.transform(utf8.decoder).join(),
      );
    }
    return _responseBytes(response);
  }

  Future<Map<String, Object?>> previewDesktopPlugin(XFile file) =>
      _sendDesktopPluginPackage(file, '$_pluginsPath/preview');

  Future<Map<String, Object?>> uploadDesktopPlugin(XFile file, String client) =>
      _sendDesktopPluginPackage(
        file,
        '$_pluginsPath/upload?client=${Uri.encodeQueryComponent(client)}',
      );

  Future<Map<String, Object?>> _sendDesktopPluginPackage(
    XFile file,
    String path,
  ) async {
    if (await file.length() > 8 * 1024 * 1024) {
      throw const SageApiException('Plugin package exceeds 8 MiB');
    }
    final request = await _request('POST', baseUri.resolve(path));
    request.headers.contentType = ContentType.binary;
    request.add(await file.readAsBytes());
    final response = await request.close();
    return (_unwrap(await _decodeResponse(response), response.statusCode)
            as Map)
        .cast<String, Object?>();
  }

  Future<Object?> desktopPluginStorage(
    String id,
    String digest,
    Map<String, Object?> body,
  ) => _json('POST', '$_pluginsPath/$id/$digest/storage', body: body);

  Future<Map<String, Object?>> desktopPluginPermission(
    String id,
    String digest,
    Map<String, Object?> body, {
    bool grant = false,
  }) async =>
      (await _json(
                'POST',
                '$_pluginsPath/$id/$digest/permission?grant=$grant',
                body: body,
              )
              as Map)
          .cast<String, Object?>();

  Future<Object?> desktopPluginHttps(
    String id,
    String digest,
    String endpoint,
    Object? body,
  ) async {
    final path =
        '$_pluginsPath/$id/$digest/https/${Uri.encodeComponent(endpoint)}';
    final request = await _request('POST', baseUri.resolve(path));
    request.headers.contentType = ContentType.json;
    request.add(utf8.encode(jsonEncode(body)));
    final response = await request.close();
    return _unwrap(await _decodeResponse(response), response.statusCode);
  }

  String _rsiPath(String agentId) =>
      '/api/v2/agents/${Uri.encodeComponent(agentId)}/rsi';

  Future<Map<String, Object?>> rsiHistory(String agentId) async =>
      (await _json('GET', _rsiPath(agentId)) as Map).cast<String, Object?>();

  Future<void> deleteRsiRun(String agentId, String runId) async {
    await _json(
      'DELETE',
      '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}',
    );
  }

  Future<Map<String, Object?>> startRsi(
    String agentId,
    Map<String, Object?> body,
  ) async => (await _json('POST', _rsiPath(agentId), body: body) as Map)
      .cast<String, Object?>();

  Future<Map<String, Object?>> importRsiDataset(
    String agentId,
    Map<String, Object?> dataset,
  ) async =>
      (await _json('POST', '${_rsiPath(agentId)}/datasets', body: dataset)
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiDataset(
    String agentId,
    String versionId,
  ) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/datasets/${Uri.encodeComponent(versionId)}',
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiRunDataset(
    String agentId,
    String runId,
  ) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/dataset',
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> reviseRsiDataset(
    String agentId,
    String versionId,
    Map<String, Object?> revision,
  ) async =>
      (await _json(
                'POST',
                '${_rsiPath(agentId)}/datasets/${Uri.encodeComponent(versionId)}/revisions',
                body: revision,
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> importRsiScorer(
    String agentId,
    Map<String, Object?> scorer,
  ) async =>
      (await _json('POST', '${_rsiPath(agentId)}/scorers', body: scorer) as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> importRsiUserSimulator(
    String agentId,
    Map<String, Object?> module,
  ) async =>
      (await _json('POST', '${_rsiPath(agentId)}/user-simulators', body: module)
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> importRsiEvaluationPlan(
    String agentId,
    Map<String, Object?> plan,
  ) async =>
      (await _json('POST', '${_rsiPath(agentId)}/evaluation-plans', body: plan)
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiRun(
    String agentId,
    String runId, {
    int afterSequence = 0,
  }) => _rsiOverview(agentId, runId, afterSequence);

  Future<Map<String, Object?>> retryRsiOverview(
    String agentId,
    String runId,
    int afterSequence,
  ) => _rsiOverview(agentId, runId, afterSequence, retry: true);

  Future<Map<String, Object?>> _rsiOverview(
    String agentId,
    String runId,
    int afterSequence, {
    bool retry = false,
  }) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}'
                    '?after_sequence=$afterSequence&overview=true${retry ? '&retry_overview=true' : ''}',
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiEvents(
    String agentId,
    String runId,
    int afterSequence,
  ) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/events?after_sequence=$afterSequence',
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiResultCase(
    String agentId,
    String runId,
    String part,
  ) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/result/$part',
              )
              as Map)
          .cast<String, Object?>();

  Future<void> exportRsiResult(
    String agentId,
    String runId,
    String path,
  ) async {
    final uri = baseUri.resolve(
      '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/result/export',
    );
    final response = await (await _request('GET', uri)).close();
    if (response.statusCode != HttpStatus.ok) {
      _unwrap(await _decodeResponse(response), response.statusCode);
      throw const SageApiException('RSI result export failed.');
    }
    final target = File(path);
    final temporary = await target.parent.createTemp('.sage-rsi-export-');
    try {
      final file = File(
        '${temporary.path}${Platform.pathSeparator}result.json',
      );
      await response.pipe(file.openWrite());
      await file.rename(path);
    } finally {
      await temporary.delete(recursive: true);
    }
  }

  Future<Map<String, Object?>> resumeRsi(String agentId, String runId) async =>
      (await _json(
                'POST',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/resume',
              )
              as Map)
          .cast<String, Object?>();

  Future<void> cancelRsi(String agentId, String runId) async {
    await _json(
      'POST',
      '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/cancel',
    );
  }

  Future<Map<String, Object?>> resumeRsiTests(
    String agentId,
    String runId,
  ) async =>
      (await _json(
                'POST',
                '${_rsiPath(agentId)}/runs/${Uri.encodeComponent(runId)}/resume-tests',
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> rsiVersion(
    String agentId,
    String versionId,
  ) async =>
      (await _json(
                'GET',
                '${_rsiPath(agentId)}/versions/${Uri.encodeComponent(versionId)}?overview=true',
              )
              as Map)
          .cast<String, Object?>();

  Future<AgentConfiguration> saveRsiVersionAsAgent(
    String agentId,
    String versionId,
    String name,
    String requestId,
  ) async => AgentConfiguration.fromJson(
    (await _json(
              'POST',
              '${_rsiPath(agentId)}/versions/${Uri.encodeComponent(versionId)}/save-as-agent',
              body: {'name': name, 'request_id': requestId},
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<void> applyRsiVersion(
    String agentId,
    String versionId,
    String fingerprint,
  ) async {
    await _json(
      'POST',
      '${_rsiPath(agentId)}/versions/${Uri.encodeComponent(versionId)}/apply',
      body: {'confirmed': true, 'expected_fingerprint': fingerprint},
    );
  }

  Future<void> syncStudio(String studioId, Map<String, Object?> body) async {
    await _json(
      'PUT',
      '/api/v2/studios/${Uri.encodeComponent(studioId)}',
      body: body,
    );
  }

  Future<Map<String, Object?>?> studioRun(
    String studioId,
    String memberId,
    String turnId,
  ) async {
    final value = await _json(
      'GET',
      '/api/v2/studios/${Uri.encodeComponent(studioId)}/members/${Uri.encodeComponent(memberId)}/turns/${Uri.encodeComponent(turnId)}/run',
    );
    return value is Map ? value.cast<String, Object?>() : null;
  }

  Future<Map<String, Object?>> studioMessages(
    String studioId, {
    int afterSequence = 0,
  }) async =>
      (await _json(
                'GET',
                '/api/v2/studios/${Uri.encodeComponent(studioId)}/messages?after_sequence=$afterSequence&limit=100',
              )
              as Map)
          .cast<String, Object?>();

  Future<bool> health() async {
    try {
      final request = await _request(
        'GET',
        baseUri.resolve('/health'),
      ).timeout(const Duration(seconds: 1));
      final response = await request.close().timeout(
        const Duration(seconds: 1),
      );
      final body = await utf8.decoder.bind(response).join();
      if (response.statusCode != HttpStatus.ok) return false;
      final envelope = jsonDecode(body);
      if (envelope is! Map || envelope['data'] is! Map) return false;
      final data = envelope['data'] as Map;
      return data['status'] == 'ok' &&
          data['protocol'] == sageSidecarProtocol &&
          data['revision'] == sageSidecarRevision &&
          (expectedBuildId == null || data['build_id'] == expectedBuildId);
    } on Object {
      return false;
    }
  }

  Future<Map<String, Object?>> attachRuntimeClient(String clientId) async {
    final value = await _json('PUT', '/api/v2/runtime/clients/$clientId');
    return (value as Map).cast<String, Object?>();
  }

  Future<Map<String, Object?>> detachRuntimeClient(String clientId) async {
    final value = await _json('DELETE', '/api/v2/runtime/clients/$clientId');
    return (value as Map).cast<String, Object?>();
  }

  Future<Map<String, Object?>> shutdownRuntimeIfIdle() async {
    final value = await _json('POST', '/api/v2/runtime/shutdown-if-idle');
    return (value as Map).cast<String, Object?>();
  }

  Future<List<AgentSummary>> listAgents() async {
    final value = await _json('GET', '/api/v2/agents');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                AgentSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<UsageOverview> getUsageOverview({int days = 30}) async {
    final offset = DateTime.now().timeZoneOffset.inMinutes;
    final value = await _json(
      'GET',
      '/api/v2/usage/overview?days=$days&timezone_offset_minutes=$offset',
    );
    return UsageOverview.fromJson((value as Map).cast<String, Object?>());
  }

  Future<AgentConfiguration> cloneAgent(String sourceId, String name) async =>
      AgentConfiguration.fromJson(
        (await _json(
                  'POST',
                  '/api/v2/agents',
                  body: {'name': name, 'source_agent_id': sourceId},
                )
                as Map)
            .cast<String, Object?>(),
      );

  Future<AgentConfiguration> createAgent(String name) => _createAgent(name);

  Future<AgentConfiguration> createAgentFromPreset(String name, String preset) =>
      _createAgent(name, preset: preset);

  Future<AgentConfiguration> _createAgent(
    String name, {
    String? preset,
  }) async => AgentConfiguration.fromJson(
    (await _json(
              'POST',
              '/api/v2/agents',
              body: {'name': name, 'preset': ?preset},
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<List<SkillSummary>> listSkills(String agentId) async {
    final value = await _json(
      'GET',
      '/api/v2/agents/${Uri.encodeComponent(agentId)}/skills',
    );
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                SkillSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<AgentConfiguration> getAgentConfiguration(String agentId) async =>
      AgentConfiguration.fromJson(
        (await _json(
                  'GET',
                  '/api/v2/agents/${Uri.encodeComponent(agentId)}/settings',
                )
                as Map)
            .cast<String, Object?>(),
      );

  Future<AgentConfiguration> patchAgentConfiguration(
    String agentId,
    Map<String, Object?> patch,
  ) async {
    // A sidecar can outlive and be reused by a newer Flutter process. Keep the
    // transport compatible with sidecars that predate the runtime_variables
    // name while retaining the canonical field inside the client.
    final compatiblePatch = Map<String, Object?>.of(patch);
    if (compatiblePatch.containsKey('runtime_variables')) {
      compatiblePatch['system_context'] = compatiblePatch.remove(
        'runtime_variables',
      );
    }
    return AgentConfiguration.fromJson(
      (await _json(
                'PATCH',
                '/api/v2/agents/${Uri.encodeComponent(agentId)}/settings',
                body: compatiblePatch,
              )
              as Map)
          .cast<String, Object?>(),
    );
  }

  Future<List<AgentSummary>> deleteAgent(String agentId) async {
    final value = await _json(
      'DELETE',
      '/api/v2/agents/${Uri.encodeComponent(agentId)}',
    );
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                AgentSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  String toolCatalogLanguage = 'en';

  Future<List<ToolSummary>> listTools() async {
    final language = Uri.encodeQueryComponent(toolCatalogLanguage);
    final value = await _json('GET', '/api/v2/tools?lang=$language');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                ToolSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<List<SkillSummary>> listSkillCatalog() async {
    final value = await _json('GET', '/api/v2/skills');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                SkillSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<String> getSkillContent(String skillName) async {
    final value = await _json(
      'GET',
      '/api/v2/skills/${Uri.encodeComponent(skillName)}/content',
    );
    return value?.toString() ?? '';
  }

  Future<List<String>> importSkillFolder(String path) async {
    final value = await _json(
      'POST',
      '/api/v2/skills/import-folder',
      body: {'path': path},
    );
    final raw = value is Map ? value['imported_names'] : null;
    return raw is List ? [for (final item in raw) item.toString()] : const [];
  }

  Future<void> deleteSkill(String skillName) async {
    await _json('DELETE', '/api/v2/skills/${Uri.encodeComponent(skillName)}');
  }

  Future<List<ModelProviderSummary>> listModelProviders() async {
    final value = await _json('GET', '/api/v2/model-providers');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                ModelProviderSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<String> revealModelProviderApiKey(String providerId) async {
    final value =
        (await _json(
                  'GET',
                  '/api/v2/model-providers/${Uri.encodeComponent(providerId)}/api-key',
                )
                as Map)
            .cast<String, Object?>();
    return value['api_key']?.toString() ?? '';
  }

  Future<ModelProviderSummary> createModelProvider(
    Map<String, Object?> value,
  ) async => ModelProviderSummary.fromJson(
    (await _json('POST', '/api/v2/model-providers', body: value) as Map)
        .cast<String, Object?>(),
  );

  Future<ModelProviderSummary> patchModelProvider(
    String providerId,
    Map<String, Object?> patch,
  ) async => ModelProviderSummary.fromJson(
    (await _json(
              'PATCH',
              '/api/v2/model-providers/${Uri.encodeComponent(providerId)}',
              body: patch,
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<Map<String, Object?>> verifyModelProviderCapabilities(
    Map<String, Object?> draft, {
    String? providerId,
    void Function(String stage, int completed, int total)? onProgress,
  }) async {
    final path = providerId == null
        ? '/api/v2/model-providers/verify-capabilities'
        : '/api/v2/model-providers/${Uri.encodeComponent(providerId)}/verify-capabilities';
    if (onProgress == null) {
      return (await _json('POST', path, body: draft) as Map)
          .cast<String, Object?>();
    }
    await for (final frame in _ndjson(
      'POST',
      '$path?stream=true',
      body: draft,
    )) {
      switch (frame['kind']) {
        case 'progress':
          onProgress(
            frame['stage'] as String,
            frame['completed'] as int,
            frame['total'] as int,
          );
        case 'result':
          return (frame['data'] as Map).cast<String, Object?>();
        case 'error':
          throw _httpError(frame['status'] as int, jsonEncode(frame));
        case null when frame['code'] == 0 && frame['data'] is Map:
          return (frame['data'] as Map).cast<String, Object?>();
      }
    }
    throw const SageApiException(
      'Model capability check ended without a result.',
    );
  }

  Future<List<ModelProviderSummary>> deleteModelProvider(
    String providerId,
  ) async {
    final value = await _json(
      'DELETE',
      '/api/v2/model-providers/${Uri.encodeComponent(providerId)}',
    );
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                ModelProviderSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<List<McpConnectionSummary>> listMcpConnections() async {
    final value = await _json('GET', '/api/v2/mcp-connections');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                McpConnectionSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<McpConnectionSummary> addMcpConnection(
    Map<String, Object?> value,
  ) async => McpConnectionSummary.fromJson(
    (await _json('POST', '/api/v2/mcp-connections', body: value) as Map)
        .cast<String, Object?>(),
  );

  Future<McpConnectionSummary> updateMcpConnection(
    String name,
    Map<String, Object?> value,
  ) async => McpConnectionSummary.fromJson(
    (await _json(
              'PUT',
              '/api/v2/mcp-connections/${Uri.encodeComponent(name)}',
              body: value,
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<McpConnectionSummary> setMcpConnectionEnabled(
    String name,
    bool enabled,
  ) async => McpConnectionSummary.fromJson(
    (await _json(
              'PUT',
              '/api/v2/mcp-connections/${Uri.encodeComponent(name)}/enabled?enabled=$enabled',
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<List<ComponentSummary>> listComponents() async {
    final value = await _json('GET', '/api/v2/components');
    return value is List
        ? [
            for (final item in value)
              if (item is Map)
                ComponentSummary.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<void> selectComponent(
    String componentId,
    String pluginId, {
    Map<String, Object?> config = const {},
  }) async {
    await _json(
      'PUT',
      '/api/v2/components/${Uri.encodeComponent(componentId)}/selection',
      body: {'plugin_id': pluginId, 'config': config},
    );
  }

  Future<DesktopSettings> getSettings() async => DesktopSettings.fromJson(
    (await _json('GET', '/api/v2/settings') as Map).cast<String, Object?>(),
  );

  Future<DesktopSettings> saveSettings(DesktopSettings settings) async =>
      DesktopSettings.fromJson(
        (await _json('PUT', '/api/v2/settings', body: settings.toJson()) as Map)
            .cast<String, Object?>(),
      );

  Future<DesktopSettings> patchSettings(Map<String, Object?> patch) async =>
      DesktopSettings.fromJson(
        (await _json('PATCH', '/api/v2/settings', body: patch) as Map)
            .cast<String, Object?>(),
      );

  Future<DesktopProject> addProject(String path, {String name = ''}) async =>
      DesktopProject.fromJson(
        (await _json(
                  'POST',
                  '/api/v2/projects',
                  body: {'name': name, 'path': path},
                )
                as Map)
            .cast<String, Object?>(),
      );

  Future<void> removeProject(String projectId) async {
    await _json('DELETE', '/api/v2/projects/${Uri.encodeComponent(projectId)}');
  }

  Future<List<WorkspaceFileNode>> workspaceTree({
    required String agentId,
    String workspaceId = '',
  }) async {
    final uri = _uri('/api/v2/workspaces/tree', {
      'agent_id': agentId,
      if (workspaceId.isNotEmpty) 'workspace_id': workspaceId,
    });
    final value = await _jsonUri('GET', uri);
    final raw = value is Map ? value['files'] : null;
    return raw is List
        ? [
            for (final item in raw)
              if (item is Map)
                WorkspaceFileNode.fromJson(item.cast<String, Object?>()),
          ]
        : const [];
  }

  Future<WorkspaceFileContent> workspaceFile({
    required String agentId,
    required String path,
    String workspaceId = '',
  }) async {
    final request = await _request(
      'GET',
      _uri('/api/v2/workspaces/file', {
        'agent_id': agentId,
        'path': path,
        if (workspaceId.isNotEmpty) 'workspace_id': workspaceId,
      }),
    );
    final response = await request.close();
    final bytes = await _responseBytes(response);
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw _httpError(response.statusCode, utf8.decode(bytes));
    }
    return WorkspaceFileContent(
      bytes: bytes,
      mediaType:
          response.headers.contentType?.mimeType ?? 'application/octet-stream',
    );
  }

  Future<UploadedAttachment> upload({
    required String agentId,
    required XFile file,
    String workspaceId = '',
  }) async {
    final size = await file.length();
    if (size > _maxUploadBytes) {
      throw const SageApiException('Upload exceeds the 64 MiB limit.');
    }
    final boundary =
        '----sage-v2-${DateTime.now().microsecondsSinceEpoch}-${Random().nextInt(1 << 32)}';
    final bytes = await file.readAsBytes();
    final request = await _request(
      'POST',
      baseUri.resolve('/api/v2/workspaces/upload'),
    );
    request.headers.set(
      HttpHeaders.contentTypeHeader,
      'multipart/form-data; boundary=$boundary',
    );
    void writeUtf8(String value) => request.add(utf8.encode(value));
    void field(String name, String value) {
      writeUtf8('--$boundary\r\n');
      writeUtf8('Content-Disposition: form-data; name="$name"\r\n\r\n');
      writeUtf8('$value\r\n');
    }

    field('agent_id', agentId);
    if (workspaceId.isNotEmpty) field('workspace_id', workspaceId);
    writeUtf8('--$boundary\r\n');
    writeUtf8(
      'Content-Disposition: form-data; name="file"; filename="${_safeHeader(file.name)}"\r\n',
    );
    writeUtf8('Content-Type: application/octet-stream\r\n\r\n');
    request.add(bytes);
    writeUtf8('\r\n--$boundary--\r\n');
    final response = await request.close();
    final decoded = await _decodeResponse(response);
    final data = _unwrap(decoded, response.statusCode);
    return UploadedAttachment.fromJson((data as Map).cast<String, Object?>());
  }

  Future<Map<String, Object?>> createTerminal({
    required String agentId,
    String workspaceId = '',
    int columns = 100,
    int rows = 30,
  }) async =>
      (await _json(
                'POST',
                '/api/v2/terminals',
                body: {
                  'agent_id': agentId,
                  'workspace_id': workspaceId,
                  'columns': columns,
                  'rows': rows,
                },
              )
              as Map)
          .cast<String, Object?>();

  Stream<Map<String, Object?>> terminalEvents(
    String sessionId, {
    int afterSequence = 0,
  }) => _ndjson(
    'GET',
    '/api/v2/terminals/${Uri.encodeComponent(sessionId)}/events'
        '?after_sequence=$afterSequence',
  );

  Future<void> writeTerminal(String sessionId, String data) => _command(
    '/api/v2/terminals/${Uri.encodeComponent(sessionId)}/input',
    body: {'data': base64Encode(utf8.encode(data))},
  );

  Future<void> resizeTerminal(
    String sessionId, {
    required int columns,
    required int rows,
  }) => _command(
    '/api/v2/terminals/${Uri.encodeComponent(sessionId)}/resize',
    body: {'columns': columns, 'rows': rows},
  );

  Future<void> closeTerminal(String sessionId) async {
    try {
      await _json(
        'DELETE',
        '/api/v2/terminals/${Uri.encodeComponent(sessionId)}',
      );
    } on SageApiException catch (exception) {
      if (exception.statusCode != HttpStatus.notFound) rethrow;
    }
  }

  Stream<Map<String, Object?>> startRun(Map<String, Object?> body) => _ndjson(
    'POST',
    '/api/v2/runs/stream',
    body: {
      ...body,
      if (desktopClientId != null) 'desktop_client_id': desktopClientId,
    },
  );

  Stream<Map<String, Object?>> subscribeRun(
    String runId, {
    required int afterSequence,
    int previewSequence = 0,
    String? previewEpoch,
  }) => _ndjson(
    'GET',
    Uri.parse('/api/v2/runs/${Uri.encodeComponent(runId)}/events')
        .replace(
          queryParameters: {
            'after_sequence': '$afterSequence',
            if (previewEpoch != null) ...{
              'preview_sequence': '$previewSequence',
              'preview_epoch': previewEpoch,
            },
          },
        )
        .toString(),
  );

  Future<Map<String, Object?>> getRun(String runId) async =>
      (await _json('GET', '/api/v2/runs/${Uri.encodeComponent(runId)}') as Map)
          .cast<String, Object?>();

  Future<List<Map<String, Object?>>> getSessionTree(String sessionId) async {
    final value = await _json(
      'GET',
      '/api/v2/sessions/${Uri.encodeComponent(sessionId)}/tree',
    );
    return value is List
        ? [
            for (final item in value)
              if (item is Map) item.cast<String, Object?>(),
          ]
        : const [];
  }

  Stream<Map<String, Object?>> subscribeSessionTree(String sessionId) =>
      _ndjson(
        'GET',
        '/api/v2/sessions/${Uri.encodeComponent(sessionId)}/tree/events',
      );

  Future<List<Map<String, Object?>>> getWorkerSessionEvents(
    String sessionId, {
    required int afterSequence,
    required int limit,
  }) async {
    final value = await _json(
      'GET',
      '/api/v2/sessions/${Uri.encodeComponent(sessionId)}/events'
          '?after_sequence=$afterSequence&limit=$limit',
    );
    return [
      for (final item in value as List)
        (item as Map).cast<String, Object?>(),
    ];
  }

  Future<BackgroundTaskPage> listBackgroundTasks({
    String? sessionId,
    String? cursor,
  }) async => BackgroundTaskPage.fromJson(
    (await _json(
              'GET',
              Uri(
                path: '/api/v2/tasks',
                queryParameters: {
                  'source_session_id': ?sessionId,
                  'cursor': ?cursor,
                },
              ).toString(),
            )
            as Map)
        .cast<String, Object?>(),
  );

  Future<BackgroundTask> getBackgroundTask(String id) async =>
      BackgroundTask.fromJson(
        (await _json('GET', '/api/v2/tasks/${Uri.encodeComponent(id)}') as Map)
            .cast<String, Object?>(),
      );

  Future<void> updateBackgroundTask(String id, String requestId, String text) =>
      _command(
        '/api/v2/tasks/${Uri.encodeComponent(id)}/instructions',
        body: {'request_id': requestId, 'text': text},
      );

  Future<void> stopBackgroundTask(String id, String requestId) => _command(
    '/api/v2/tasks/${Uri.encodeComponent(id)}/stop',
    body: {'request_id': requestId},
  );

  Future<void> replyBackgroundTask(
    String id,
    String decision, {
    required Map<String, Object?> expected,
    required Map<String, Object?> payload,
  }) => _command(
    '/api/v2/tasks/${Uri.encodeComponent(id)}/reply',
    body: {'decision': decision, 'expected': expected, 'payload': payload},
  );

  Future<Uint8List> downloadBackgroundArtifact(
    String taskId,
    String artifactId,
  ) async {
    final request = await _request(
      'GET',
      baseUri.resolve(
        '/api/v2/tasks/${Uri.encodeComponent(taskId)}/artifacts/${Uri.encodeComponent(artifactId)}',
      ),
    );
    final response = await request.close();
    if (response.statusCode != 200) {
      throw _httpError(
        response.statusCode,
        await response.transform(utf8.decoder).join(),
      );
    }
    return _responseBytes(response);
  }

  Future<void> pause(String runId) =>
      _command('/api/v2/runs/${Uri.encodeComponent(runId)}/pause');

  Future<void> resume(String runId) =>
      _command('/api/v2/runs/${Uri.encodeComponent(runId)}/resume');

  Future<void> cancel(String runId) =>
      _command('/api/v2/runs/${Uri.encodeComponent(runId)}/cancel');

  Future<void> deleteSession(String sessionId) async {
    try {
      await _json(
        'DELETE',
        '/api/v2/sessions/${Uri.encodeComponent(sessionId)}',
      );
    } on SageApiException catch (exception) {
      // DELETE is idempotent. Older reusable sidecars may still report 404
      // after the authoritative Session state has already disappeared.
      if (exception.statusCode != HttpStatus.notFound) rethrow;
    }
  }

  Future<Uint8List> exportOpenUiDeck(
    Map<String, Object?> surface,
    bool dark,
  ) async {
    final value =
        await _json(
              'GET',
              '/api/v2/sessions/${Uri.encodeComponent(surface['session_id'].toString())}/openui/${Uri.encodeComponent(surface['surface_id'].toString())}/pptx?revision=${surface['revision']}&dark=$dark',
            )
            as Map;
    return base64Decode(value['base64'] as String);
  }

  Future<List<Map<String, Object?>>> getOpenUiSurfaces(String sessionId) async {
    final value = await _json(
      'GET',
      '/api/v2/sessions/${Uri.encodeComponent(sessionId)}/openui',
    );
    return value is List
        ? [
            for (final surface in value)
              if (surface is Map) surface.cast<String, Object?>(),
          ]
        : [];
  }

  Future<void> steer(
    String runId,
    String turnId,
    String text, {
    List<ChatMessageContent> content = const [],
  }) => _command(
    '/api/v2/runs/${Uri.encodeComponent(runId)}/steer',
    body: {
      'turn_id': turnId,
      'text': text,
      if (content.isNotEmpty)
        'content': [for (final part in content) part.toJson()],
    },
  );

  Future<void> replyInteraction(
    String runId, {
    required String interactionId,
    required String decision,
    Map<String, Object?> payload = const {},
  }) => _command(
    '/api/v2/runs/${Uri.encodeComponent(runId)}/interactions/reply',
    body: {
      'interaction_id': interactionId,
      'decision': decision,
      'payload': payload,
    },
  );

  Future<void> _command(
    String path, {
    Map<String, Object?> body = const {},
  }) async {
    await _json('POST', path, body: body);
  }

  Stream<Map<String, Object?>> _ndjson(
    String method,
    String path, {
    Map<String, Object?>? body,
  }) async* {
    final request = await _request(method, baseUri.resolve(path), body: body);
    final response = await request.close();
    if (response.statusCode < 200 || response.statusCode >= 300) {
      final text = await response.transform(utf8.decoder).join();
      throw _httpError(response.statusCode, text);
    }
    await for (final line
        in response.transform(utf8.decoder).transform(const LineSplitter())) {
      if (line.trim().isEmpty) continue;
      final decoded = jsonDecode(line);
      if (decoded is Map) yield decoded.cast<String, Object?>();
    }
  }

  Future<Object?> _json(
    String method,
    String path, {
    Map<String, Object?>? body,
  }) => _jsonUri(method, baseUri.resolve(path), body: body);

  Future<Object?> _jsonUri(
    String method,
    Uri uri, {
    Map<String, Object?>? body,
  }) async {
    final request = await _request(method, uri, body: body);
    final response = await request.close();
    final decoded = await _decodeResponse(response);
    return _unwrap(decoded, response.statusCode);
  }

  Future<HttpClientRequest> _request(
    String method,
    Uri uri, {
    Map<String, Object?>? body,
  }) async {
    final token = authToken;
    if (token == null || token.isEmpty) {
      throw const SageApiException(
        'Desktop sidecar launch capability is unavailable.',
      );
    }
    final request = await _http.openUrl(method, uri);
    request.headers.set(HttpHeaders.authorizationHeader, 'Bearer $token');
    request.headers.set(HttpHeaders.acceptHeader, 'application/json');
    if (body != null) {
      final bytes = utf8.encode(jsonEncode(body));
      request.headers.contentType = ContentType.json;
      request.contentLength = bytes.length;
      request.add(bytes);
    }
    return request;
  }

  Future<Object?> _decodeResponse(HttpClientResponse response) async {
    final text = await response.transform(utf8.decoder).join();
    if (text.isEmpty) return null;
    try {
      return jsonDecode(text);
    } on FormatException {
      if (response.statusCode < 200 || response.statusCode >= 300) {
        throw _httpError(response.statusCode, text);
      }
      rethrow;
    }
  }

  Object? _unwrap(Object? decoded, int statusCode) {
    if (statusCode < 200 || statusCode >= 300) {
      throw _httpError(statusCode, jsonEncode(decoded));
    }
    if (decoded is Map) {
      if (decoded['code'] == 0) return decoded['data'];
      if (decoded.containsKey('detail')) {
        throw _httpError(statusCode, jsonEncode(decoded));
      }
    }
    return decoded;
  }

  SageApiException _httpError(int statusCode, String body) {
    var message = body;
    String? code;
    String? category;
    var metadata = const <String, Object?>{};
    try {
      final value = jsonDecode(body);
      if (value is Map) {
        final detail = value['detail'];
        if (detail is Map) {
          message = (detail['message'] ?? value['message'] ?? body).toString();
          code = detail['code']?.toString();
          category = detail['category']?.toString();
          final rawMetadata = detail['metadata'];
          if (rawMetadata is Map) {
            metadata = rawMetadata.cast<String, Object?>();
          }
        } else {
          message = (detail ?? value['message'] ?? body).toString();
        }
      }
    } on FormatException {
      // Keep the original response body.
    }
    return SageApiException(
      message,
      statusCode: statusCode,
      code: code,
      category: category,
      metadata: metadata,
    );
  }

  Uri _uri(String path, Map<String, String> query) =>
      baseUri.resolve(path).replace(queryParameters: query);

  Future<Uint8List> _responseBytes(HttpClientResponse response) async {
    final builder = BytesBuilder(copy: false);
    await for (final value in response) {
      builder.add(value);
    }
    return builder.takeBytes();
  }

  String _safeHeader(String value) => value.replaceAll(RegExp(r'[\r\n"]'), '_');

  void close() {
    authToken = null;
    _http.close(force: true);
  }
}
