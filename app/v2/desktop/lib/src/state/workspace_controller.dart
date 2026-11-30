import 'dart:async';
import 'dart:convert';
import 'dart:io' show InternetAddress, SocketException;
import 'dart:math';
import 'dart:ui' show Locale;

import 'package:file_selector/file_selector.dart' as file_selector;
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../api/runtime_host.dart';
import '../api/v2_api.dart';
import '../models.dart';
import '../studio_models.dart';
import '../localization/app_localizations.dart';
import '../services/terminal_service.dart';
import '../services/image_clipboard.dart';
import '../usage_models.dart';

import 'desktop_plugins.dart';

part 'workspace_studio.dart';

typedef PreferencesLoader = Future<SharedPreferences> Function();

class WorkspaceController extends ChangeNotifier {
  factory WorkspaceController({
    V2ApiClient? api,
    RuntimeHost? runtimeHost,
    PreferencesLoader? preferencesLoader,
  }) {
    if (api == null && runtimeHost == null) {
      final host = RuntimeHost();
      return WorkspaceController._(
        api: host.api,
        runtimeHost: host,
        preferencesLoader: preferencesLoader,
      );
    }
    return WorkspaceController._(
      api: api ?? runtimeHost!.api,
      runtimeHost: runtimeHost,
      preferencesLoader: preferencesLoader,
    );
  }

  WorkspaceController._({
    required this._api,
    this._runtimeHost,
    PreferencesLoader? preferencesLoader,
  }) : _preferencesLoader = preferencesLoader ?? SharedPreferences.getInstance;

  static const agentWorkspaceId = 'agent-workspace';
  static const _conversationsKey = 'sage.desktop_v2.conversations.v1';
  static const _collapsedProjectsKey =
      'sage.desktop_v2.collapsed_projects.v1';
  static const archivedConversationsKey =
      'sage.desktop_v2.archived_conversations.v1';
  static const _largeStreamingDeltaThreshold = 24;
  static const _streamingTextRevealInterval = Duration(milliseconds: 24);

  final V2ApiClient _api;
  late final DesktopPlugins desktopPlugins = DesktopPlugins(
    _api,
    _runtimeHost?.clientId ?? _id('plugin-window'),
    _runtimeHost?.ensureReady,
  );
  final Map<String, String> _pluginDraftInsertions = {};

  String? takePluginDraftInsertion(String id) =>
      _pluginDraftInsertions.remove(id);

  void insertPluginDraft(String text) {
    final conversation = composerConversation;
    if (conversation == null || viewingSubSession) {
      throw StateError('There is no active composer');
    }
    _pluginDraftInsertions.update(
      conversation.id,
      (old) => '$old\n$text',
      ifAbsent: () => text,
    );
    notifyListeners();
  }

  final RuntimeHost? _runtimeHost;
  final PreferencesLoader _preferencesLoader;
  final Map<String, List<Conversation>> _conversations = {};
  final Map<String, List<Conversation>> _archivedConversationCache = {};
  final Map<String, StreamSubscription<Map<String, Object?>>> _streams = {};
  final Map<String, StreamSubscription<Map<String, Object?>>> _treeStreams = {};
  final Map<String, Timer> _treeReconnectTimers = {};
  final Map<String, Set<String>> _preferredSkills = {};
  final Map<String, List<UploadedAttachment>> _attachments = {};
  final Map<String, List<ComposerReference>> _composerReferences = {};
  final Map<String, int> _reconnectAttempts = {};
  final Set<String> _recoveringStreams = {};
  final Set<String> _hydratingOpenUi = {};
  final Set<String> _hydratingSessionTrees = {};
  final Set<String> _startingApprovedPlans = {};
  final Map<String, String> _planFeedbackDrafts = {};

  String planFeedbackDraft(String interactionId) =>
      _planFeedbackDrafts[interactionId] ?? '';

  void setPlanFeedbackDraft(String interactionId, String text) {
    if (text.isEmpty) {
      _planFeedbackDrafts.remove(interactionId);
    } else {
      _planFeedbackDrafts[interactionId] = text;
    }
  }

  final Set<ChatMessage> _pendingTextReveals = {};
  final Random _sessionIdRandom = Random.secure();
  Timer? _workspaceRefreshTimer;
  Timer? _agentStatusTimer;
  bool _agentStatusPolling = false;
  Timer? _streamingTextRevealTimer;
  Timer? _runtimeActivitySaveTimer;
  bool _runtimeActivitySavePending = false;
  Future<void> _agentPatchTail = Future<void>.value();
  int _agentPatchRevision = 0;
  final Map<String, AgentConfiguration> _confirmedAgents = {};
  final Map<String, int> _agentWriteVersions = {};
  final Map<String, int> _pendingAgentWrites = {};
  Future<void> _settingsSaveTail = Future<void>.value();
  DesktopSettings? _settingsIntent;
  int _settingsAgentRevision = 0;
  int _settingsCatalogRevision = 0;
  int _mcpCatalogRevision = 0;
  int _usageOverviewRevision = 0;
  bool _disposed = false;

  void _notifyStudioChanged() => notifyListeners();

  final List<Studio> studios = [];
  Timer? _studioPollTimer;
  final Stopwatch _studioSweepClock = Stopwatch()..start();
  final Set<String> _studioRefreshing = {};
  final Set<String> _studioAccessDenied = {};
  final Set<String> _studioRecovering = {};
  final Map<String, Future<void>> _studioSyncs = {};
  final Set<String> _hostStudios = {};
  String selectedStudioId = '';
  String selectedStudioMemberId = '';
  String studioRecipientId = '';
  final List<String> studioRecipientIds = [];
  final Set<String> _studioDispatching = {};
  final Set<String> _studioSending = {};
  static const _studiosKey = 'sage.desktop_v2.studios.v1';

  SharedPreferences? _preferences;
  final Set<String> _collapsedProjectIds = {};
  List<AgentSummary> agents = const [];
  List<SkillSummary> _skills = const [];
  String? _skillsAgentId;
  int _skillsRefreshRevision = 0;
  List<SkillSummary> get skills =>
      _skillsAgentId != null && _skillsAgentId == composerAgentId
      ? _skills
      : const [];
  List<SkillSummary> skillCatalog = const [];
  List<ToolSummary> toolCatalog = const [];
  List<ModelProviderSummary> modelProviders = const [];
  List<McpConnectionSummary> mcpConnections = const [];
  List<ComponentSummary> components = const [];
  AgentConfiguration? agentConfiguration;
  bool settingsCatalogLoading = false;
  String settingsAgentLoadingId = '';
  DesktopSettings settings = const DesktopSettings();
  List<WorkspaceFileNode> files = const [];
  WorkspaceFileNode? selectedFile;
  WorkspaceFileContent? selectedFileContent;
  String selectedGroupId = agentWorkspaceId;
  String selectedAgentId = '';
  String selectedConversationId = '';
  String selectedSubSessionId = '';
  bool loading = true;
  bool filesLoading = false;
  bool archivedConversationsLoaded = false;
  String? error;
  UsageOverview? usageOverview;
  bool usageOverviewLoading = false;
  String? usageOverviewError;
  late final TerminalService terminalService = TerminalService(_api);

  List<WorkspaceGroup> get groups => [
    WorkspaceGroup(
      id: agentWorkspaceId,
      name: 'Agent Workspace',
      workspaceId: '',
      conversations: _visibleConversations(agentWorkspaceId),
    ),
    for (final project in settings.projects)
      WorkspaceGroup(
        id: project.id,
        name: project.name,
        workspaceId: project.id,
        project: project,
        conversations: _visibleConversations(project.id),
      ),
  ];

  List<Conversation> _visibleConversations(String groupId) => [
    for (final value in _conversations.putIfAbsent(groupId, () => []))
      if (!value.archived) value,
  ];

  List<ArchivedConversationEntry> get archivedConversations {
    final groupNames = <String, String>{
      agentWorkspaceId: 'Agent Workspace',
      for (final project in settings.projects) project.id: project.name,
    };
    final values = <ArchivedConversationEntry>[
      for (final entry in _archivedConversationCache.entries)
        for (final conversation in entry.value)
          ArchivedConversationEntry(
            groupId: entry.key,
            groupName: groupNames[entry.key] ?? entry.key,
            conversation: conversation,
          ),
    ];
    values.sort(
      (left, right) => (right.conversation.archivedAt ?? DateTime(0)).compareTo(
        left.conversation.archivedAt ?? DateTime(0),
      ),
    );
    return values;
  }

  List<WorkspaceGroup> get projectGroups => [
    for (final group in groups)
      if (group.project != null && !group.project!.isRsi) group,
  ];

  List<Conversation> get agentWorkspaceConversations =>
      _visibleConversations(agentWorkspaceId);

  WorkspaceGroup get selectedGroup => groups.firstWhere(
    (value) => value.id == selectedGroupId,
    orElse: () => groups.first,
  );

  Conversation? get selectedConversation {
    for (final value in _conversations.putIfAbsent(selectedGroupId, () => [])) {
      if (value.archived) continue;
      if (value.id == selectedConversationId) return value;
    }
    return null;
  }

  Conversation? get selectedDisplayConversation {
    final root = selectedConversation;
    if (root == null || selectedSubSessionId.isEmpty) return root;
    return root.subSessions
        .where((value) => value.sessionId == selectedSubSessionId)
        .firstOrNull;
  }

  bool get viewingSubSession => selectedSubSessionId.isNotEmpty;

  Conversation? get composerConversation =>
      selectedStudio?.draft ?? selectedConversation;
  String get composerConversationId =>
      selectedStudio?.id ?? selectedConversationId;
  String get composerAgentId => selectedStudio == null
      ? selectedAgentId
      : selectedStudio!.members
            .firstWhere(
              (m) =>
                  m.id ==
                  (studioRecipientIds.firstOrNull ??
                      selectedStudio!.coordinatorId),
            )
            .agentId;

  Set<String> get preferredSkills =>
      _preferredSkills.putIfAbsent(composerConversationId, () => <String>{});

  List<UploadedAttachment> get attachments =>
      _attachments.putIfAbsent(composerConversationId, () => []);

  List<ComposerReference> get composerReferences {
    final references = _composerReferences.putIfAbsent(
      composerConversationId,
      () => <ComposerReference>[],
    );
    var hydratedAttachment = false;
    for (final attachment in attachments) {
      final alreadyRepresented = references.any(
        (reference) =>
            reference.path == attachment.path ||
            reference.path == attachment.virtualPath,
      );
      if (alreadyRepresented) continue;
      references.add(
        ComposerReference(
          fileName: attachment.name,
          path: attachment.virtualPath.isEmpty
              ? attachment.path
              : attachment.virtualPath,
          text: '',
          isDirectory: attachment.isDirectory,
        ),
      );
      hydratedAttachment = true;
    }
    if (hydratedAttachment) {
      scheduleMicrotask(() {
        if (!_disposed) notifyListeners();
      });
    }
    return references;
  }

  bool conversationAgentDeleted(Conversation conversation) =>
      conversation.agentId.isNotEmpty &&
      !agents.any((agent) => agent.id == conversation.agentId);

  bool get selectedConversationAgentDeleted =>
      selectedConversation != null &&
      conversationAgentDeleted(selectedConversation!);

  bool get canSend {
    final conversation = selectedConversation;
    if (loading ||
        viewingSubSession ||
        selectedConversationAgentDeleted ||
        selectedAgentId.isEmpty ||
        conversation == null) {
      return false;
    }
    if ((conversation.pendingInteraction != null &&
            conversation.status != RunStatus.suspended) ||
        conversation.status == RunStatus.suspending) {
      return false;
    }
    if (conversation.status == RunStatus.running ||
        conversation.status == RunStatus.starting) {
      return conversation.runId.isNotEmpty && conversation.turnId.isNotEmpty;
    }
    return true;
  }

  Future<T> _readSidecar<T>(Future<T> Function() read) async {
    try {
      return await read();
    } on SocketException {
      final host = _runtimeHost;
      if (host == null) rethrow;
      await host.ensureReady();
      return read();
    }
  }

  Future<Map<String, Object?>> rsiHistory(String agentId) =>
      _readSidecar(() => _api.rsiHistory(agentId));
  Future<void> deleteRsiRun(String agentId, String runId) =>
      _api.deleteRsiRun(agentId, runId);
  Future<Map<String, Object?>> importRsiDataset(
    String agentId,
    Map<String, Object?> dataset,
  ) => _api.importRsiDataset(agentId, dataset);
  Future<Map<String, Object?>> rsiDataset(String agentId, String versionId) =>
      _api.rsiDataset(agentId, versionId);
  Future<Map<String, Object?>> rsiRunDataset(String agentId, String runId) =>
      _api.rsiRunDataset(agentId, runId);
  Future<Map<String, Object?>> reviseRsiDataset(
    String agentId,
    String versionId,
    Map<String, Object?> revision,
  ) => _api.reviseRsiDataset(agentId, versionId, revision);

  Future<Map<String, Object?>> importRsiScorer(
    String agentId,
    Map<String, Object?> scorer,
  ) => _api.importRsiScorer(agentId, scorer);

  Future<Map<String, Object?>> importRsiUserSimulator(
    String agentId,
    Map<String, Object?> module,
  ) => _api.importRsiUserSimulator(agentId, module);

  Future<Map<String, Object?>> importRsiEvaluationPlan(
    String agentId,
    Map<String, Object?> plan,
  ) => _api.importRsiEvaluationPlan(agentId, plan);
  Future<Map<String, Object?>> rsiRun(
    String agentId,
    String runId, {
    int afterSequence = 0,
  }) => _readSidecar(
    () => _api.rsiRun(agentId, runId, afterSequence: afterSequence),
  );
  Future<Map<String, Object?>> retryRsiOverview(
    String agentId,
    String runId,
    int afterSequence,
  ) => _readSidecar(() => _api.retryRsiOverview(agentId, runId, afterSequence));

  Future<Map<String, Object?>> rsiEvents(
    String agentId,
    String runId,
    int afterSequence,
  ) => _readSidecar(() => _api.rsiEvents(agentId, runId, afterSequence));

  Future<Map<String, Object?>> rsiResultCase(
    String agentId,
    String runId,
    String part,
  ) => _readSidecar(() => _api.rsiResultCase(agentId, runId, part));

  Future<void> exportRsiResult(String agentId, String runId, String path) =>
      _api.exportRsiResult(agentId, runId, path);

  Future<Map<String, Object?>> rsiVersion(String agentId, String versionId) =>
      _readSidecar(() => _api.rsiVersion(agentId, versionId));
  Future<Map<String, Object?>> startRsi(
    String agentId,
    Map<String, Object?> request,
  ) async {
    final run = await _api.startRsi(agentId, request);
    await refreshAgentStatuses();
    return run;
  }

  Future<void> resumeRsi(String agentId, String runId) async {
    await _api.resumeRsi(agentId, runId);
    await refreshAgentStatuses();
  }

  Future<void> cancelRsi(String agentId, String runId) async {
    await _api.cancelRsi(agentId, runId);
    await refreshAgentStatuses();
  }

  Future<void> resumeRsiTests(String agentId, String runId) async {
    await _api.resumeRsiTests(agentId, runId);
    await refreshAgentStatuses();
  }

  Future<AgentConfiguration> saveRsiVersionAsAgent(
    String agentId,
    String versionId,
    String name,
    String requestId,
  ) async {
    final created = await _api.saveRsiVersionAsAgent(
      agentId,
      versionId,
      name,
      requestId,
    );
    if (_disposed) return created;
    agents = [
      ...agents.where((agent) => agent.id != created.id),
      AgentSummary(id: created.id, name: created.name),
    ];
    _confirmedAgents[created.id] = created;
    notifyListeners();
    await refreshAgentStatuses();
    return created;
  }

  Future<void> applyRsiVersion(
    String agentId,
    String versionId,
    String fingerprint,
  ) async {
    await _api.applyRsiVersion(agentId, versionId, fingerprint);
    await loadSettingsCatalog(agentId: agentId);
    await refreshAgentStatuses();
    await refreshSkills();
  }

  Future<void> refreshAgentStatuses() async {
    if (_disposed || _agentStatusPolling) return;
    _agentStatusPolling = true;
    try {
      final values = await _api.listAgents();
      if (!_disposed &&
          !listEquals(
            agents.map((a) => (a.id, a.name, a.isDefault, a.rsiStatus)).toList(),
            values.map((a) => (a.id, a.name, a.isDefault, a.rsiStatus)).toList(),
          )) {
        agents = values;
        notifyListeners();
      }
    } on Object {
      // A temporary polling failure must not discard the visible catalog.
    } finally {
      _agentStatusPolling = false;
      if (_agentStatusTimer != null) _scheduleAgentStatusRefresh();
    }
  }

  void _scheduleAgentStatusRefresh() {
    if (_disposed) return;
    _agentStatusTimer?.cancel();
    final active = agents.any(
      (agent) => agent.rsiStatus == 'queued' || agent.rsiStatus == 'running',
    );
    _agentStatusTimer = Timer(
      Duration(seconds: active ? 4 : 30),
      refreshAgentStatuses,
    );
  }

  Future<void> initialize() async {
    loading = true;
    error = null;
    notifyListeners();
    try {
      await _runtimeHost?.ensureReady();
      _preferences = await _preferencesLoader();
      final collapsedProjects = _preferences?.get(_collapsedProjectsKey);
      _collapsedProjectIds.clear();
      if (collapsedProjects is List) {
        _collapsedProjectIds.addAll(collapsedProjects.whereType<String>());
      }
      _restoreConversations();
      _restoreStudios();
      final values = await Future.wait<Object>([
        _api.listAgents(),
        _api.getSettings(),
      ]);
      agents = values[0] as List<AgentSummary>;
      _scheduleAgentStatusRefresh();
      settings = values[1] as DesktopSettings;
      selectedAgentId = _initialAgentId();
      if (_visibleConversations(selectedGroupId).isEmpty) {
        createConversation(notify: false);
      }
      selectedConversationId = _visibleConversations(selectedGroupId).first.id;
      _adoptConversationAgent();
      _studioSweepClock.reset();
      for (final studio in studios) {
        if (_hostStudios.contains(studio.id) ||
            _studioNeedsFastPolling(studio)) {
          unawaited(recoverStudio(studio, background: true));
        }
      }
      _startStudioPolling();
      if (_runtimeHost != null) {
        desktopPlugins.start();
      }
      loading = false;
      notifyListeners();
      await Future.wait([
        _hydrateSelectedConversation(),
        _restoreStartupActivity(),
        refreshSkills(),
        refreshFiles(),
      ]);
    } on Object catch (exception, stackTrace) {
      debugPrint('Sage Desktop v2 initialization failed: $exception');
      debugPrintStack(stackTrace: stackTrace);
      error = exception.toString();
    } finally {
      loading = false;
      notifyListeners();
    }
  }

  Future<void> loadUsageOverview({int days = 30}) async {
    if (_disposed) return;
    final revision = ++_usageOverviewRevision;
    usageOverviewLoading = true;
    usageOverviewError = null;
    notifyListeners();
    try {
      final value = await _api.getUsageOverview(days: days);
      if (_disposed || revision != _usageOverviewRevision) return;
      usageOverview = value;
    } on Object catch (exception) {
      if (_disposed || revision != _usageOverviewRevision) return;
      usageOverviewError = exception.toString();
    } finally {
      if (!_disposed && revision == _usageOverviewRevision) {
        usageOverviewLoading = false;
        notifyListeners();
      }
    }
  }

  String _initialAgentId() {
    final configured = settings.defaultAgentId;
    if (configured != null && agents.any((value) => value.id == configured)) {
      return configured;
    }
    for (final value in agents) {
      if (value.isDefault) return value.id;
    }
    return agents.isEmpty ? '' : agents.first.id;
  }

  void createConversation({bool notify = true}) {
    selectedStudioId = '';
    selectedStudioMemberId = '';
    if (!agents.any((agent) => agent.id == selectedAgentId)) {
      selectedAgentId = _initialAgentId();
    }
    final conversation = Conversation(
      id: _id('conversation'),
      agentId: selectedAgentId,
      preferInteractiveUi: settings.defaultInteractiveUi,
    );
    _conversations
        .putIfAbsent(selectedGroupId, () => [])
        .insert(0, conversation);
    selectedConversationId = conversation.id;
    selectedSubSessionId = '';
    _persist();
    if (notify) notifyListeners();
  }

  Future<void> createAgentWorkspaceConversation() async {
    selectedGroupId = agentWorkspaceId;
    createConversation(notify: false);
    selectedFile = null;
    selectedFileContent = null;
    notifyListeners();
    await Future.wait([refreshSkills(), refreshFiles()]);
  }

  Future<void> selectAgentWorkspaceConversation(String id) async {
    final leavingStudio = selectedStudioId.isNotEmpty;
    selectedStudioId = '';
    selectedStudioMemberId = '';
    if (leavingStudio) notifyListeners();
    if (selectedGroupId == agentWorkspaceId &&
        selectedConversationId == id &&
        selectedSubSessionId.isEmpty) {
      return;
    }
    selectedGroupId = agentWorkspaceId;
    selectedConversationId = id;
    selectedSubSessionId = '';
    _adoptConversationAgent();
    selectedFile = null;
    selectedFileContent = null;
    notifyListeners();
    unawaited(_hydrateSelectedConversation());
    await Future.wait([refreshSkills(), refreshFiles()]);
  }

  bool isProjectExpanded(String id) => !_collapsedProjectIds.contains(id);

  Future<void> setProjectExpanded(String id, bool expanded) async {
    final changed = expanded
        ? _collapsedProjectIds.remove(id)
        : _collapsedProjectIds.add(id);
    if (!changed) return;
    notifyListeners();
    try {
      await _preferences?.setStringList(
        _collapsedProjectsKey,
        _collapsedProjectIds.toList(),
      );
    } on Object catch (exception) {
      debugPrint('Could not save project expansion state: $exception');
    }
  }

  Future<void> selectGroup(String id) async {
    final leavingStudio = selectedStudioId.isNotEmpty;
    selectedStudioId = '';
    selectedStudioMemberId = '';
    if (leavingStudio) notifyListeners();
    if (selectedGroupId == id) return;
    selectedGroupId = id;
    final values = _visibleConversations(selectedGroupId);
    if (values.isEmpty) createConversation(notify: false);
    selectedConversationId = _visibleConversations(selectedGroupId).first.id;
    selectedSubSessionId = '';
    _adoptConversationAgent();
    selectedFile = null;
    selectedFileContent = null;
    notifyListeners();
    unawaited(_hydrateSelectedConversation());
    await Future.wait([refreshSkills(), refreshFiles()]);
  }

  Future<void> selectConversation(String groupId, String id) async {
    final leavingStudio = selectedStudioId.isNotEmpty;
    selectedStudioId = '';
    selectedStudioMemberId = '';
    if (leavingStudio) notifyListeners();
    final conversation = _visibleConversations(
      groupId,
    ).where((value) => value.id == id).firstOrNull;
    if (conversation == null) return;
    if (selectedGroupId == groupId &&
        selectedConversationId == id &&
        selectedSubSessionId.isEmpty) {
      return;
    }
    selectedGroupId = groupId;
    selectedConversationId = id;
    selectedSubSessionId = '';
    _adoptConversationAgent();
    selectedFile = null;
    selectedFileContent = null;
    notifyListeners();
    unawaited(_hydrateSelectedConversation());
    await Future.wait([refreshSkills(), refreshFiles()]);
  }

  void selectSubSession(String conversationId, String sessionId, {String? groupId}) {
    if (groupId != null) selectedGroupId = groupId;
    selectedStudioId = '';
    selectedStudioMemberId = '';
    selectedConversationId = conversationId;
    selectedSubSessionId = sessionId;
    _adoptConversationAgent();
    notifyListeners();
    unawaited(_hydrateSelectedConversation());
  }

  Future<void> selectAgent(String id) async {
    if (selectedConversationAgentDeleted) return;
    if (id == selectedAgentId || !agents.any((value) => value.id == id)) return;
    selectedAgentId = id;
    final conversation = selectedConversation;
    if (conversation != null && conversation.status == RunStatus.idle) {
      conversation.agentId = id;
    }
    notifyListeners();
    await Future.wait([refreshSkills(), refreshFiles()]);
  }

  void _adoptConversationAgent() {
    final value = selectedConversation?.agentId ?? '';
    if (value.isNotEmpty) selectedAgentId = value;
  }

  Future<void> refreshSkills() async {
    final revision = ++_skillsRefreshRevision;
    if (selectedAgentId.isEmpty) {
      _skills = const [];
      _skillsAgentId = null;
      return;
    }
    final agentId = composerAgentId;
    try {
      final values = await _api.listSkills(agentId);
      if (_disposed || revision != _skillsRefreshRevision) return;
      _skillsAgentId = agentId;
      _skills = values;
      if (agentId != composerAgentId) return;
      preferredSkills.removeWhere(
        (name) => !values.any((value) => value.name == name),
      );
      notifyListeners();
    } on Object catch (exception) {
      if (_disposed || revision != _skillsRefreshRevision) return;
      error = exception.toString();
      notifyListeners();
    }
  }

  void toggleSkill(String name) {
    final values = preferredSkills;
    values.contains(name) ? values.remove(name) : values.add(name);
    notifyListeners();
  }

  String? _loadedFilesRoot;
  int _filesRefreshGeneration = 0;

  String get workspaceFilesRoot =>
      selectedGroup.project?.path ?? settings.agentWorkspacePath;

  String? localWorkspaceRootFor(WorkspaceFileNode node) {
    final root = workspaceFilesRoot;
    if (!hasLocalWorkspaceFiles ||
        root.isEmpty ||
        root != _loadedFilesRoot ||
        filesLoading ||
        !identical(_findFile(files, node.path), node)) {
      return null;
    }
    return root;
  }

  bool get hasLocalWorkspaceFiles {
    final host = _api.baseUri.host;
    return host == 'localhost' ||
        InternetAddress.tryParse(host)?.isLoopback == true;
  }

  Future<void> refreshFiles() async {
    if (selectedAgentId.isEmpty) return;
    final generation = ++_filesRefreshGeneration;
    final workspaceRoot = workspaceFilesRoot;
    final workspaceId = selectedGroup.workspaceId;
    WorkspaceFileNode? selectionToReload;
    filesLoading = true;
    notifyListeners();
    try {
      final loaded = await _api.workspaceTree(
        agentId: selectedAgentId,
        workspaceId: workspaceId,
      );
      if (generation != _filesRefreshGeneration) return;
      files = loaded;
      _loadedFilesRoot = workspaceRoot;
      final selectedPath = selectedFile?.path;
      if (selectedPath != null) {
        selectionToReload = _findFile(files, selectedPath);
      }
      if (selectedPath != null && selectionToReload == null) {
        selectedFile = null;
        selectedFileContent = null;
      }
    } on Object catch (exception) {
      if (generation == _filesRefreshGeneration) error = exception.toString();
    } finally {
      if (generation == _filesRefreshGeneration) {
        filesLoading = false;
        notifyListeners();
      }
    }
    if (selectionToReload != null) {
      await openFile(selectionToReload, keepPreview: true);
    }
  }

  WorkspaceFileNode? _findFile(List<WorkspaceFileNode> nodes, String path) {
    for (final node in nodes) {
      if (node.path == path) return node;
      final nested = _findFile(node.children, path);
      if (nested != null) return nested;
    }
    return null;
  }

  int _fileOpenGeneration = 0;

  Future<void> openFile(
    WorkspaceFileNode node, {
    bool keepPreview = false,
  }) async {
    if (node.isDirectory) return;
    final generation = ++_fileOpenGeneration;
    final workspace = workspaceFilesRoot;
    final retain = keepPreview && selectedFile?.path == node.path;
    selectedFile = node;
    if (!retain) {
      selectedFileContent = null;
      notifyListeners();
    }
    bool current() =>
        !_disposed &&
        generation == _fileOpenGeneration &&
        workspace == workspaceFilesRoot &&
        selectedFile?.path == node.path;
    try {
      final content = await _api.workspaceFile(
        agentId: selectedAgentId,
        workspaceId: selectedGroup.workspaceId,
        path: node.path,
      );
      if (!current()) return;
      _recordReplayHtml(node, selectedFileContent, content);
      selectedFileContent = content;
    } on Object catch (exception) {
      if (!current()) return;
      error = exception.toString();
    }
    notifyListeners();
  }

  void _recordReplayHtml(
    WorkspaceFileNode node,
    WorkspaceFileContent? previous,
    WorkspaceFileContent content,
  ) {
    final conversation = selectedDisplayConversation;
    if (conversation == null ||
        conversation.processPanels.isEmpty ||
        !RegExp(r'\.html?$', caseSensitive: false).hasMatch(node.name) ||
        content.bytes.length > 64 * 1024) {
      return;
    }
    final panel = conversation.processPanels.last;
    final completedAt = panel.completedAt;
    final now = DateTime.now();
    if (!panel.running &&
        (completedAt == null ||
            now.difference(completedAt) > const Duration(seconds: 3))) {
      return;
    }
    final frames = conversation.replayHtml;
    if (frames.length >= 12) return;
    final source = utf8.decode(content.bytes, allowMalformed: true);
    if (frames.lastOrNull?.path == node.path && frames.last.source == source) {
      return;
    }
    if (frames.isEmpty &&
        previous != null &&
        previous.bytes.length <= 64 * 1024) {
      final baseline = utf8.decode(previous.bytes, allowMalformed: true);
      if (baseline != source) {
        frames.add(ReplayHtmlFrame(panel.startedAt, node.path, baseline));
      }
    }
    frames.add(ReplayHtmlFrame(now, node.path, source));
    _persist();
  }

  bool isWorkspaceNodeReferenced(WorkspaceFileNode? node) {
    if (node == null) return false;
    final virtualPath = _workspaceVirtualPath(node.path);
    return attachments.any((value) => value.virtualPath == virtualPath);
  }

  void referenceWorkspaceNode(WorkspaceFileNode node) {
    var changed = false;
    if (!isWorkspaceNodeReferenced(node)) {
      _addWorkspaceNodeAttachment(node);
      changed = true;
    }
    final references = _composerReferences.putIfAbsent(
      composerConversationId,
      () => [],
    );
    if (!references.any((reference) => reference.path == node.path)) {
      references.add(
        ComposerReference(
          fileName: node.name,
          path: node.path,
          text: '',
          isDirectory: node.isDirectory,
        ),
      );
      changed = true;
    }
    if (changed) notifyListeners();
  }

  void _addWorkspaceNodeAttachment(WorkspaceFileNode node) {
    attachments.add(
      UploadedAttachment(
        name: node.name,
        path: node.path,
        virtualPath: _workspaceVirtualPath(node.path),
        size: node.size,
        isDirectory: node.isDirectory,
      ),
    );
  }

  void referenceWorkspaceSelection(WorkspaceFileNode node, String selection) {
    final selectedText = selection.trim();
    if (selectedText.isEmpty || node.isDirectory) return;
    if (!isWorkspaceNodeReferenced(node)) {
      _addWorkspaceNodeAttachment(node);
    }
    final references = _composerReferences.putIfAbsent(
      composerConversationId,
      () => [],
    );
    references
      ..removeWhere(
        (reference) =>
            (reference.path == node.path ||
                reference.path == _workspaceVirtualPath(node.path)) &&
            reference.text.isEmpty,
      )
      ..add(
        ComposerReference(
          fileName: node.name,
          path: node.path,
          text: selectedText,
        ),
      );
    notifyListeners();
  }

  void referenceMessage(
    ChatMessage message,
    String selection, {
    required String label,
  }) {
    final selectedText = selection.trim();
    if (selectedText.isEmpty) return;
    final references = _composerReferences.putIfAbsent(
      composerConversationId,
      () => [],
    );
    references.add(
      ComposerReference(
        fileName: label,
        path: 'conversation://${message.id}',
        text: selectedText,
        citationLabel: label,
      ),
    );
    notifyListeners();
  }

  void removeComposerReference(ComposerReference value) {
    final references = _composerReferences.putIfAbsent(
      composerConversationId,
      () => <ComposerReference>[],
    );
    references.remove(value);
    final sameSourceRemains = references.any(
      (reference) => reference.path == value.path,
    );
    if (!sameSourceRemains) {
      attachments.removeWhere(
        (attachment) =>
            attachment.path == value.path ||
            attachment.virtualPath == value.path,
      );
    }
    notifyListeners();
  }

  void clearComposerReferences(String conversationId) {
    if (_composerReferences.remove(conversationId) != null) {
      notifyListeners();
    }
  }

  String _workspaceVirtualPath(String path) {
    final normalized = path
        .replaceAll('\\', '/')
        .split('/')
        .where((part) => part.isNotEmpty && part != '.')
        .join('/');
    String? configured;
    for (final component in components) {
      if (component.id != 'execution.sandbox') continue;
      final useHostPath =
          component.activeConfig['workspace_path_mode'] == 'host';
      final value = useHostPath
          ? (selectedGroup.project?.path ?? settings.agentWorkspacePath)
          : component.activeConfig['workspace_root']?.toString();
      if (value != null && value.startsWith('/') && value != '/') {
        configured = value.replaceAll('\\', '/');
      }
      break;
    }
    final workspaceRoot = (configured ?? '/workspace').replaceFirst(
      RegExp(r'/+$'),
      '',
    );
    return '$workspaceRoot/$normalized';
  }

  Future<void> chooseAndUploadFile() async {
    final scopeId = composerConversationId;
    final agentId = composerAgentId;
    final workspaceId = selectedStudio == null ? selectedGroup.workspaceId : '';
    final file = await file_selector.openFile();
    if (file == null || agentId.isEmpty) return;
    await _uploadComposerFile(
      file,
      scopeId: scopeId,
      agentId: agentId,
      workspaceId: workspaceId,
    );
  }

  Future<bool> pasteClipboardImage() async {
    final scopeId = composerConversationId;
    final agentId = composerAgentId;
    final workspaceId = selectedStudio == null ? selectedGroup.workspaceId : '';
    if (agentId.isEmpty) return false;
    try {
      final bytes = await ImageClipboard.readPng();
      if (bytes == null || bytes.isEmpty) return false;
      await _uploadComposerFile(
        file_selector.XFile.fromData(
          bytes,
          mimeType: 'image/png',
          // Native XFile derives the name from path; bytes remain in memory.
          path: 'clipboard-${DateTime.now().microsecondsSinceEpoch}.png',
        ),
        scopeId: scopeId,
        agentId: agentId,
        workspaceId: workspaceId,
      );
      return true;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      return true;
    }
  }

  Future<void> _uploadComposerFile(
    file_selector.XFile file, {
    required String scopeId,
    required String agentId,
    required String workspaceId,
  }) async {
    try {
      final uploaded = await _api.upload(
        agentId: agentId,
        workspaceId: workspaceId,
        file: file,
      );
      _attachments.putIfAbsent(scopeId, () => []).add(uploaded);
      _composerReferences
          .putIfAbsent(scopeId, () => [])
          .add(
            ComposerReference(
              fileName: uploaded.name,
              path: uploaded.virtualPath.isEmpty
                  ? uploaded.path
                  : uploaded.virtualPath,
              text: '',
              isDirectory: uploaded.isDirectory,
            ),
          );
      if (composerConversationId == scopeId) await refreshFiles();
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<WorkspaceFileContent> loadAttachmentPreview(
    UploadedAttachment attachment,
  ) => _api.workspaceFile(
    agentId: composerAgentId,
    workspaceId: selectedStudio == null ? selectedGroup.workspaceId : '',
    path: attachment.path,
  );

  Future<WorkspaceFileContent> loadMessageReference(String source) async {
    final path = _workspaceRelativePath(source);
    final node = _findFile(files, path);
    if (node?.isDirectory == true) {
      final listing = node!.children
          .map((child) => '${child.name}${child.isDirectory ? '/' : ''}')
          .join('\n');
      return WorkspaceFileContent(
        bytes: Uint8List.fromList(utf8.encode(listing)),
        mediaType: 'text/plain',
      );
    }
    return _api.workspaceFile(
      agentId: selectedAgentId,
      workspaceId: selectedGroup.workspaceId,
      path: path,
    );
  }

  String _workspaceRelativePath(String source) {
    final normalized = source
        .replaceAll('\\', '/')
        .replaceFirst(RegExp(r'/+$'), '');
    final roots = <String>{'/workspace'};
    void addRoot(Object? value) {
      final root = value
          ?.toString()
          .replaceAll('\\', '/')
          .replaceFirst(RegExp(r'/+$'), '');
      if (root != null && root.startsWith('/') && root.length > 1) {
        roots.add(root);
      }
    }

    addRoot(settings.agentWorkspacePath);
    addRoot(selectedGroup.project?.path);
    final configuredSandbox = settings.componentConfigs['execution.sandbox'];
    addRoot(configuredSandbox?['workspace_root']);
    for (final component in components) {
      if (component.id != 'execution.sandbox') continue;
      addRoot(component.activeConfig['workspace_root']);
      break;
    }
    final sortedRoots = roots.toList()
      ..sort((left, right) => right.length.compareTo(left.length));
    for (final root in sortedRoots) {
      if (normalized == root) return '';
      if (normalized.startsWith('$root/')) {
        return normalized.substring(root.length + 1);
      }
    }
    return normalized.replaceFirst(RegExp(r'^/+'), '');
  }

  void removeAttachment(UploadedAttachment value) {
    attachments.remove(value);
    composerReferences.removeWhere(
      (reference) =>
          reference.path == value.path || reference.path == value.virtualPath,
    );
    notifyListeners();
  }

  Future<void> addProject() async {
    final path = await file_selector.getDirectoryPath();
    if (path == null || path.isEmpty) return;
    try {
      final project = await _api.addProject(path);
      settings = settings.copyWith(projects: [...settings.projects, project]);
      _conversations.putIfAbsent(project.id, () => []);
      await selectGroup(project.id);
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> removeProject(String projectId) async {
    final project = settings.projects
        .where((value) => value.id == projectId)
        .firstOrNull;
    if (project == null) return;
    try {
      await _api.removeProject(project.id);
      settings = settings.copyWith(
        projects: settings.projects
            .where((value) => value.id != project.id)
            .toList(),
      );
      unawaited(setProjectExpanded(project.id, true));
      if (selectedGroupId == project.id) {
        selectedGroupId = agentWorkspaceId;
        if (_visibleConversations(selectedGroupId).isEmpty) {
          createConversation(notify: false);
        }
        selectedConversationId = _visibleConversations(
          selectedGroupId,
        ).first.id;
        selectedSubSessionId = '';
        _adoptConversationAgent();
        selectedFile = null;
        selectedFileContent = null;
        await refreshFiles();
      }
    } on Object catch (exception) {
      error = exception.toString();
    }
    notifyListeners();
  }

  Future<void> saveSettings(DesktopSettings value) {
    final before = (_settingsIntent ?? settings).toJson();
    final after = value.toJson();
    final patch = <String, Object?>{
      for (final entry in after.entries)
        if (jsonEncode(before[entry.key]) != jsonEncode(entry.value))
          entry.key: entry.value,
    };
    _settingsIntent = value;
    final operation = _sendSettings(_settingsSaveTail, patch);
    _settingsSaveTail = operation.then<void>(
      (_) {
        if (identical(_settingsIntent, value)) _settingsIntent = null;
      },
      onError: (Object _) {
        if (identical(_settingsIntent, value)) _settingsIntent = null;
      },
    );
    return operation;
  }

  Future<void> _sendSettings(
    Future<void> previous,
    Map<String, Object?> patch,
  ) async {
    await previous;
    try {
      if (_disposed) return;
      final value = DesktopSettings.fromJson({...settings.toJson(), ...patch});
      final languageChanged = settings.language != value.language;
      final workspaceChanged =
          settings.agentWorkspacePath != value.agentWorkspacePath;
      final componentConfigurationChanged =
          !mapEquals(settings.componentSelections, value.componentSelections) ||
          jsonEncode(settings.componentConfigs) !=
              jsonEncode(value.componentConfigs);
      final saved = await _api.patchSettings(patch);
      if (_disposed) return;
      settings = saved;
      if (languageChanged) {
        _syncToolCatalogLanguage();
        toolCatalog = await _api.listTools();
      }
      if (componentConfigurationChanged) {
        components = await _api.listComponents();
      }
      if (workspaceChanged && selectedGroupId == agentWorkspaceId) {
        selectedFile = null;
        selectedFileContent = null;
        await refreshFiles();
      } else {
        notifyListeners();
      }
    } on Object catch (exception) {
      if (!_disposed) {
        error = exception.toString();
        notifyListeners();
      }
      rethrow;
    }
  }

  Future<String?> chooseAgentWorkspace({required String confirmButtonText}) =>
      file_selector.getDirectoryPath(
        initialDirectory: settings.agentWorkspacePath.isEmpty
            ? null
            : settings.agentWorkspacePath,
        confirmButtonText: confirmButtonText,
        canCreateDirectories: true,
      );

  Future<void> loadSettingsCatalog({String? agentId}) async {
    final targetAgentId = agentId ?? selectedAgentId;
    if (_disposed || targetAgentId.isEmpty) return;
    final catalogRevision = ++_settingsCatalogRevision;
    final mcpRevision = ++_mcpCatalogRevision;
    final agentRevision = ++_settingsAgentRevision;
    final writeRevision = _agentWriteVersions[targetAgentId] ?? 0;
    settingsCatalogLoading = true;
    settingsAgentLoadingId = targetAgentId;
    notifyListeners();
    try {
      _syncToolCatalogLanguage();
      final values = await _readSidecar(
        () => Future.wait<Object>([
          _api.getAgentConfiguration(targetAgentId),
          _api.listTools(),
          _api.listSkillCatalog(),
          _api.listModelProviders(),
          _api.listMcpConnections(),
          _api.listComponents(),
        ], eagerError: true),
      );
      if (_disposed || catalogRevision != _settingsCatalogRevision) return;
      if (agentRevision == _settingsAgentRevision) {
        _adoptAgentRead(values[0] as AgentConfiguration, writeRevision);
      }
      if (mcpRevision == _mcpCatalogRevision) {
        toolCatalog = values[1] as List<ToolSummary>;
      }
      skillCatalog = values[2] as List<SkillSummary>;
      modelProviders = values[3] as List<ModelProviderSummary>;
      if (mcpRevision == _mcpCatalogRevision) {
        mcpConnections = values[4] as List<McpConnectionSummary>;
      }
      components = values[5] as List<ComponentSummary>;
    } on Object catch (exception) {
      if (!_disposed &&
          catalogRevision == _settingsCatalogRevision &&
          agentRevision == _settingsAgentRevision) {
        final language = settings.language == 'system'
            ? PlatformDispatcher.instance.locale.languageCode
            : settings.language;
        error = exception is SocketException
            ? (language == 'zh'
                  ? '暂时无法连接本地服务'
                  : 'Could not connect to the local service')
            : exception.toString();
      }
    } finally {
      if (!_disposed && catalogRevision == _settingsCatalogRevision) {
        settingsCatalogLoading = false;
        if (agentRevision == _settingsAgentRevision) {
          settingsAgentLoadingId = '';
        }
        notifyListeners();
      }
    }
  }

  void _syncToolCatalogLanguage() {
    final configured = settings.language;
    _api.toolCatalogLanguage = configured == 'system'
        ? PlatformDispatcher.instance.locale.languageCode
        : configured;
  }

  Future<String> loadSkillContent(String skillName) =>
      _api.getSkillContent(skillName);

  Future<String?> chooseSkillFolder({required String confirmButtonText}) =>
      file_selector.getDirectoryPath(
        confirmButtonText: confirmButtonText,
        canCreateDirectories: false,
      );

  Future<List<String>> importSkillFolder(String path) async {
    try {
      final imported = await _api.importSkillFolder(path);
      skillCatalog = await _api.listSkillCatalog();
      notifyListeners();
      return imported;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> deleteSkill(String skillName) async {
    try {
      await _api.deleteSkill(skillName);
      skillCatalog = await _api.listSkillCatalog();
      final configuredAgent = agentConfiguration;
      if (configuredAgent != null) {
        agentConfiguration = await _api.getAgentConfiguration(
          configuredAgent.id,
        );
      }
      if (selectedAgentId.isNotEmpty) {
        await refreshSkills();
      }
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> selectSettingsAgent(String agentId) async {
    if (_disposed ||
        agentId.isEmpty ||
        (agentConfiguration?.id == agentId && settingsAgentLoadingId.isEmpty)) {
      return;
    }
    final revision = ++_settingsAgentRevision;
    final writeRevision = _agentWriteVersions[agentId] ?? 0;
    settingsAgentLoadingId = agentId;
    notifyListeners();
    try {
      final value = await _api.getAgentConfiguration(agentId);
      if (_disposed || revision != _settingsAgentRevision) return;
      _adoptAgentRead(value, writeRevision);
    } on Object catch (exception) {
      if (!_disposed && revision == _settingsAgentRevision) {
        error = exception.toString();
      }
    } finally {
      if (!_disposed && revision == _settingsAgentRevision) {
        settingsAgentLoadingId = '';
        notifyListeners();
      }
    }
  }

  void _adoptAgentRead(AgentConfiguration value, int writeVersion) {
    if (writeVersion == (_agentWriteVersions[value.id] ?? 0) &&
        (_pendingAgentWrites[value.id] ?? 0) == 0) {
      agentConfiguration = value;
      _confirmedAgents[value.id] = value;
    } else if (agentConfiguration?.id != value.id) {
      agentConfiguration = _confirmedAgents[value.id] ?? value;
    }
  }

  Future<void> patchAgentConfiguration(Map<String, Object?> patch) {
    final current = agentConfiguration;
    if (_disposed || current == null) return Future<void>.value();
    if ((_pendingAgentWrites[current.id] ?? 0) == 0) {
      _confirmedAgents[current.id] = current;
    }
    _pendingAgentWrites[current.id] =
        (_pendingAgentWrites[current.id] ?? 0) + 1;
    _agentWriteVersions[current.id] =
        (_agentWriteVersions[current.id] ?? 0) + 1;
    final revision = ++_agentPatchRevision;
    final optimistic = current.applyPatch(patch);
    agentConfiguration = optimistic;
    _updateAgentSummary(optimistic);
    notifyListeners();
    final previous = _agentPatchTail;
    final operation = _sendAgentPatch(
      previous: previous,
      agentId: current.id,
      patch: Map<String, Object?>.from(patch),
      revision: revision,
    );
    _agentPatchTail = operation;
    return operation;
  }

  Future<void> _sendAgentPatch({
    required Future<void> previous,
    required String agentId,
    required Map<String, Object?> patch,
    required int revision,
  }) async {
    try {
      await previous;
    } on Object {
      // A later optimistic patch still needs a chance to converge the server.
    }
    try {
      final saved = await _api.patchAgentConfiguration(agentId, patch);
      _confirmedAgents[agentId] = saved;
      if (!_disposed &&
          agentConfiguration?.id == agentId &&
          revision == _agentPatchRevision) {
        agentConfiguration = saved;
        _updateAgentSummary(saved);
      }
      if (!_disposed &&
          patch.containsKey('available_skills') &&
          composerAgentId == agentId) {
        await refreshSkills();
      }
      if (!_disposed) notifyListeners();
    } on Object catch (exception) {
      if (!_disposed &&
          agentConfiguration?.id == agentId &&
          revision == _agentPatchRevision) {
        final confirmed = _confirmedAgents[agentId]!;
        agentConfiguration = confirmed;
        _updateAgentSummary(confirmed);
      }
      if (!_disposed) error = exception.toString();
      if (!_disposed) notifyListeners();
      rethrow;
    } finally {
      _agentWriteVersions[agentId] = (_agentWriteVersions[agentId] ?? 0) + 1;
      final remaining = (_pendingAgentWrites[agentId] ?? 1) - 1;
      if (remaining == 0) {
        _pendingAgentWrites.remove(agentId);
      } else {
        _pendingAgentWrites[agentId] = remaining;
      }
    }
  }

  void _updateAgentSummary(AgentConfiguration configuration) {
    agents = [
      for (final agent in agents)
        agent.id == configuration.id
            ? AgentSummary(
                id: agent.id,
                name: configuration.name,
                isDefault: agent.isDefault,
                rsiStatus: agent.rsiStatus,
              )
            : agent,
    ];
  }

  Future<AgentConfiguration> createAgent(String name, {String? preset}) =>
      _createAgent(
        () => preset == null
            ? _api.createAgent(name)
            : _api.createAgentFromPreset(name, preset),
      );

  Future<AgentConfiguration> cloneAgent(String sourceId, String name) =>
      _createAgent(() async {
        await _agentPatchTail;
        return _api.cloneAgent(sourceId, name);
      });

  Future<AgentConfiguration> _createAgent(
    Future<AgentConfiguration> Function() create,
  ) async {
    final revision = ++_settingsAgentRevision;
    try {
      final created = await create();
      if (_disposed) return created;
      agents = [...agents, AgentSummary(id: created.id, name: created.name)];
      if (revision == _settingsAgentRevision) agentConfiguration = created;
      _confirmedAgents[created.id] = created;
      notifyListeners();
      return created;
    } on Object catch (exception) {
      if (!_disposed) {
        error = exception.toString();
        notifyListeners();
      }
      rethrow;
    }
  }

  Future<String> deleteAgent(String agentId) async {
    try {
      agents = await _api.deleteAgent(agentId);
      if (agents.isEmpty) {
        throw const SageApiException('至少需要保留一个 Agent');
      }
      final replacement = agents.firstWhere(
        (value) => value.isDefault,
        orElse: () => agents.first,
      );
      if (selectedAgentId == agentId) {
        selectedAgentId = replacement.id;
      }
      _adoptConversationAgent();
      if (settings.defaultAgentId == agentId) {
        settings = settings.copyWith(defaultAgentId: replacement.id);
      }
      agentConfiguration = null;
      notifyListeners();
      await loadSettingsCatalog(agentId: replacement.id);
      await Future.wait([refreshSkills(), refreshFiles()]);
      _persist();
      return replacement.id;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  bool canManageConversation(Conversation conversation) =>
      !_treeHasActiveRun(conversation);

  void archiveConversation(String groupId, String conversationId) {
    final conversation = _conversationIn(groupId, conversationId);
    if (conversation == null || conversation.archived) return;
    if (!canManageConversation(conversation)) {
      error = '运行中的会话不能归档';
      notifyListeners();
      return;
    }
    _loadArchivedConversations(notify: false);
    _conversations[groupId]?.removeWhere((value) => value.id == conversationId);
    _archivedConversationCache
        .putIfAbsent(groupId, () => [])
        .insert(0, conversation);
    conversation.archived = true;
    conversation.archivedAt = DateTime.now();
    _selectReplacementAfterRemoval(groupId, conversationId);
    _persist();
    notifyListeners();
  }

  void restoreConversation(String groupId, String conversationId) {
    _loadArchivedConversations(notify: false);
    final conversation = _conversationIn(groupId, conversationId);
    if (conversation == null || !conversation.archived) return;
    _archivedConversationCache[groupId]?.removeWhere(
      (value) => value.id == conversationId,
    );
    _conversations.putIfAbsent(groupId, () => []).insert(0, conversation);
    conversation.archived = false;
    conversation.archivedAt = null;
    _persist();
    notifyListeners();
  }

  Future<void> deleteConversation(String groupId, String conversationId) async {
    final conversation = _conversationIn(groupId, conversationId);
    if (conversation == null) return;
    var authoritativeSessionMissing = false;
    try {
      await _refreshConversationTree(conversation);
    } on SageApiException catch (exception) {
      // A stale local row remains deletable when the authoritative Session has
      // already disappeared. Any other reconciliation failure is actionable.
      if (exception.statusCode != 404) {
        error = exception.toString();
        notifyListeners();
        return;
      }
      authoritativeSessionMissing = true;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      return;
    }
    if (!authoritativeSessionMissing && !canManageConversation(conversation)) {
      error = '运行中的会话不能删除';
      notifyListeners();
      return;
    }
    try {
      final sessionId = conversation.sessionId;
      if (sessionId != null && sessionId.isNotEmpty) {
        await _api.deleteSession(sessionId);
      }
      await _streams.remove(conversation.id)?.cancel();
      final treeSubscription = _treeStreams.remove(conversation.id);
      if (treeSubscription != null) {
        unawaited(treeSubscription.cancel());
      }
      _treeReconnectTimers.remove(conversation.id)?.cancel();
      _recoveringStreams.remove(conversation.id);
      _reconnectAttempts.remove(conversation.id);
      _preferredSkills.remove(conversation.id);
      _attachments.remove(conversation.id);
      _composerReferences.remove(conversation.id);
      _conversations[groupId]?.removeWhere(
        (value) => value.id == conversationId,
      );
      _archivedConversationCache[groupId]?.removeWhere(
        (value) => value.id == conversationId,
      );
      _selectReplacementAfterRemoval(groupId, conversationId);
      _persist();
      notifyListeners();
    } on SageApiException catch (exception) {
      if (exception.code == 'session.active_run') {
        try {
          await _refreshConversationTree(conversation);
        } on Object {
          // Preserve the typed deletion conflict if reconciliation also fails.
        }
        error = '运行中的会话不能删除';
        notifyListeners();
        return;
      }
      error = exception.toString();
      notifyListeners();
      rethrow;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> _refreshConversationTree(Conversation conversation) async {
    if (conversation.runId.isNotEmpty) {
      await _refreshConversationSnapshot(conversation);
    }
    final sessionId = conversation.sessionId;
    if (sessionId == null || sessionId.isEmpty) return;
    final nodes = await _api.getSessionTree(sessionId);
    final authoritativeSessionIds = <String>{};
    for (final node in nodes) {
      final rawSession = node['session'];
      if (rawSession is Map) {
        final childSessionId = rawSession['session_id']?.toString() ?? '';
        if (childSessionId.isNotEmpty) {
          authoritativeSessionIds.add(childSessionId);
        }
      }
      _upsertSubSession(conversation, node);
    }
    conversation.subSessions.removeWhere(
      (value) =>
          (value.sessionId ?? '').isNotEmpty &&
          !authoritativeSessionIds.contains(value.sessionId),
    );
    notifyListeners();
    _persist();
  }

  bool _treeHasActiveRun(Conversation root) =>
      _isControllable(root.status) ||
      root.subSessions.any(
        (value) => value.backgroundTaskState == null && _isControllable(value.status),
      );

  bool _isControllable(RunStatus status) => {
    RunStatus.starting,
    RunStatus.running,
    RunStatus.suspending,
    RunStatus.suspended,
  }.contains(status);

  Conversation? _conversationIn(String groupId, String conversationId) {
    for (final value in _conversations[groupId] ?? const <Conversation>[]) {
      if (value.id == conversationId) return value;
    }
    for (final value
        in _archivedConversationCache[groupId] ?? const <Conversation>[]) {
      if (value.id == conversationId) return value;
    }
    return null;
  }

  void loadArchivedConversations() => _loadArchivedConversations(notify: true);

  void _loadArchivedConversations({required bool notify}) {
    if (archivedConversationsLoaded) return;
    archivedConversationsLoaded = true;
    final raw = _preferences?.getString(archivedConversationsKey);
    if (raw != null && raw.isNotEmpty) {
      try {
        final decoded = jsonDecode(raw);
        if (decoded is Map) {
          for (final entry in decoded.entries) {
            final values = entry.value;
            if (values is! List) continue;
            _archivedConversationCache[entry.key.toString()] = [
              for (final value in values)
                if (value is Map)
                  Conversation.fromJson(value.cast<String, Object?>())
                    ..archived = true,
            ];
          }
        }
      } on FormatException {
        // A corrupt archive index must not prevent normal conversations.
      }
    }
    if (notify) notifyListeners();
  }

  void _selectReplacementAfterRemoval(String groupId, String conversationId) {
    if (selectedGroupId != groupId ||
        selectedConversationId != conversationId) {
      return;
    }
    var visible = _visibleConversations(groupId);
    if (visible.isEmpty) {
      createConversation(notify: false);
      visible = _visibleConversations(groupId);
    }
    selectedConversationId = visible.first.id;
    selectedSubSessionId = '';
    _adoptConversationAgent();
    selectedFile = null;
    selectedFileContent = null;
  }

  Future<void> setMcpConnectionEnabled(String name, bool enabled) async {
    ++_mcpCatalogRevision;
    try {
      final updated = await _api.setMcpConnectionEnabled(name, enabled);
      ++_mcpCatalogRevision;
      mcpConnections = [
        for (final value in mcpConnections)
          value.name == name ? updated : value,
      ];
      await refreshMcpConnections();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> patchModelProvider(
    String providerId,
    Map<String, Object?> patch,
  ) async {
    try {
      final updated = await _api.patchModelProvider(providerId, patch);
      modelProviders = [
        for (final value in modelProviders)
          value.id == providerId ? updated : value,
      ];
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> setDefaultModelProvider(String providerId) async {
    try {
      final updated = await _api.patchModelProvider(providerId, const {
        'is_default': true,
      });
      modelProviders = [
        for (final value in modelProviders)
          value.id == providerId
              ? updated.copyWith(isDefault: true)
              : value.copyWith(isDefault: false),
      ];
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<ModelProviderSummary> createModelProvider(
    Map<String, Object?> value,
  ) async {
    try {
      final created = await _api.createModelProvider(value);
      modelProviders = [...modelProviders, created];
      notifyListeners();
      return created;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<Map<String, Object?>> verifyModelProviderCapabilities(
    Map<String, Object?> draft, {
    String? providerId,
    void Function(String stage, int completed, int total)? onProgress,
  }) async {
    try {
      return await _api.verifyModelProviderCapabilities(
        draft,
        providerId: providerId,
        onProgress: onProgress,
      );
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<String> revealModelProviderApiKey(String providerId) async {
    try {
      return await _api.revealModelProviderApiKey(providerId);
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> deleteModelProvider(String providerId) async {
    try {
      modelProviders = await _api.deleteModelProvider(providerId);
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> refreshMcpConnections() async {
    final revision = ++_mcpCatalogRevision;
    try {
      _syncToolCatalogLanguage();
      final values = await Future.wait<Object>([
        _api.listMcpConnections(),
        _api.listTools(),
      ]);
      if (_disposed || revision != _mcpCatalogRevision) return;
      mcpConnections = values[0] as List<McpConnectionSummary>;
      toolCatalog = values[1] as List<ToolSummary>;
      notifyListeners();
    } on Object catch (exception) {
      if (_disposed || revision != _mcpCatalogRevision) return;
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> addMcpConnection(Map<String, Object?> value) async {
    ++_mcpCatalogRevision;
    try {
      final created = await _api.addMcpConnection(value);
      ++_mcpCatalogRevision;
      mcpConnections = [
        for (final connection in mcpConnections)
          if (connection.name != created.name) connection,
        created,
      ];
      components = await _api.listComponents();
      await refreshMcpConnections();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> updateMcpConnection(
    String name,
    Map<String, Object?> value,
  ) async {
    ++_mcpCatalogRevision;
    try {
      await _api.updateMcpConnection(name, value);
      components = await _api.listComponents();
      await refreshMcpConnections();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  Future<void> selectComponent(
    String componentId,
    String pluginId, {
    Map<String, Object?> config = const {},
  }) async {
    try {
      await _api.selectComponent(componentId, pluginId, config: config);
      components = await _api.listComponents();
      notifyListeners();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      rethrow;
    }
  }

  bool canRewriteLastUserMessage(
    Conversation conversation,
    ChatMessage message,
  ) {
    if (viewingSubSession || !identical(conversation, selectedConversation)) {
      return false;
    }
    if (_treeHasActiveRun(conversation)) return false;
    final lastUser = conversation.messages
        .where((value) => value.role == 'user')
        .lastOrNull;
    if (lastUser?.id != message.id) return false;
    final panel = conversation.processPanels
        .where((value) => value.anchorMessageId == message.id)
        .lastOrNull;
    return panel != null &&
        panel.runId.isNotEmpty &&
        !panel.running &&
        panel.completedAt != null;
  }

  Future<void> rewriteLastUserMessage(
    String messageId,
    String replacement,
  ) async {
    final source = selectedConversation;
    final prompt = replacement.trim();
    if (source == null) return;
    final message = source.messages
        .where((value) => value.id == messageId && value.role == 'user')
        .firstOrNull;
    if (message == null || !canRewriteLastUserMessage(source, message)) return;
    if (prompt.isEmpty && !message.content.any((part) => part.isReference)) {
      return;
    }
    final updatedContent = <ChatMessageContent>[];
    var replacedText = false;
    for (final part in message.content) {
      if (part.isReference) {
        updatedContent.add(part);
      } else if (part.isText && !replacedText) {
        if (prompt.isNotEmpty) {
          updatedContent.add(ChatMessageContent.text(prompt));
        }
        replacedText = true;
      }
    }
    if (!replacedText && prompt.isNotEmpty) {
      updatedContent.add(ChatMessageContent.text(prompt));
    }
    final targetIndex = source.processPanels.indexWhere(
      (value) => value.anchorMessageId == messageId,
    );
    if (targetIndex < 0) return;
    final previous = source.processPanels
        .take(targetIndex)
        .where(
          (value) =>
              value.runId.isNotEmpty &&
              !value.running &&
              value.completedAt != null,
        )
        .lastOrNull;
    if (previous == null) {
      final replacement = Conversation(
        id: _id('conversation'),
        agentId: source.agentId,
        approvalMode: source.approvalMode,
        invocationMode: source.invocationMode,
        preferInteractiveUi: source.preferInteractiveUi,
      );
      _replaceConversationHistory(source, replacement);
    } else {
      try {
        final replacement = await _branchPrefixFromRun(source, previous.runId);
        if (replacement == null) return;
        _replaceConversationHistory(source, replacement);
      } on Object catch (exception) {
        error = exception.toString();
        notifyListeners();
        return;
      }
    }
    await send(
      prompt,
      content: updatedContent,
      messageSkills: message.preferredSkills,
    );
  }

  Future<bool> branchFromRun(String runId) async {
    final source = selectedConversation;
    final sourceSessionId = source?.sessionId;
    if (source == null ||
        viewingSubSession ||
        sourceSessionId == null ||
        sourceSessionId.isEmpty ||
        runId.isEmpty) {
      return false;
    }
    try {
      final branch = await _branchPrefixFromRun(source, runId);
      if (branch == null) return false;
      _insertConversation(branch);
      return true;
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
      return false;
    }
  }

  Future<Conversation?> _branchPrefixFromRun(
    Conversation source,
    String runId,
  ) async {
    final panelIndex = source.processPanels.indexWhere(
      (value) =>
          value.runId == runId && !value.running && value.completedAt != null,
    );
    if (panelIndex < 0) return null;
    final snapshot = await _api.getRun(runId);
    final rawRun = snapshot['run'];
    if (rawRun is! Map || rawRun['run_id']?.toString() != runId) return null;
    final state = runStatusFromWire(rawRun['state']?.toString());
    if (!_isTerminal(state)) return null;
    final parentSessionId = rawRun['session_id']?.toString() ?? '';
    if (parentSessionId.isEmpty) return null;
    final acceptedRevision = (rawRun['accepted_session_revision'] as num?)
        ?.toInt();
    final runRevision = (rawRun['revision'] as num?)?.toInt();
    if (acceptedRevision == null || runRevision == null) return null;

    final targetPanel = source.processPanels[panelIndex];
    final anchorIndex = source.messages.indexWhere(
      (value) => value.id == targetPanel.anchorMessageId,
    );
    if (anchorIndex < 0) return null;
    var messageEnd = source.messages.length;
    for (var index = anchorIndex + 1; index < source.messages.length; index++) {
      if (source.messages[index].role == 'user') {
        messageEnd = index;
        break;
      }
    }
    return Conversation(
      id: _id('conversation'),
      title: source.title,
      agentId: source.agentId,
      parentSessionId: parentSessionId,
      parentRunId: runId,
      forkBaseSessionRevision: acceptedRevision + runRevision,
      approvalMode: source.approvalMode,
      invocationMode: source.invocationMode,
      preferInteractiveUi: source.preferInteractiveUi,
      messages: [
        for (final value in source.messages.take(messageEnd))
          ChatMessage.fromJson(value.toJson()),
      ],
      processPanels: [
        for (final value in source.processPanels.take(panelIndex + 1))
          RuntimeProcessPanel.fromJson(value.toJson()),
      ],
    );
  }

  void _replaceConversationHistory(
    Conversation target,
    Conversation replacement,
  ) {
    target
      ..title = replacement.title
      ..sessionId = null
      ..parentSessionId = replacement.parentSessionId
      ..parentRunId = replacement.parentRunId
      ..forkBaseSessionRevision = replacement.forkBaseSessionRevision
      ..parentToolCallId = null
      ..runId = ''
      ..turnId = ''
      ..runSequence = 0
      ..previewSequence = 0
      ..previewEpoch = null
      ..status = RunStatus.idle
      ..thinking = false
      ..messages = replacement.messages
      ..pendingInteraction = null
      ..completedQuestionnaire = null;
    target.runtimeEvents.clear();
    target.processPanels
      ..clear()
      ..addAll(replacement.processPanels);
    target.subSessions.clear();
    _attachments[target.id] = [];
    _composerReferences[target.id] = [];
    _persist();
    notifyListeners();
  }

  void _insertConversation(Conversation conversation) {
    _conversations
        .putIfAbsent(selectedGroupId, () => [])
        .insert(0, conversation);
    selectedConversationId = conversation.id;
    selectedSubSessionId = '';
    selectedAgentId = conversation.agentId;
    _persist();
    notifyListeners();
  }

  String? expandedOpenUiKey;
  int expandedOpenUiRevision = 0;

  Map<String, Object?>? get expandedOpenUiSurface {
    for (final message in selectedConversation?.messages ?? <ChatMessage>[]) {
      for (final surface in message.openUiSurfaces) {
        if ('${surface['message_id']}:${surface['block_index']}' ==
            expandedOpenUiKey) {
          return surface;
        }
      }
    }
    return null;
  }

  void expandOpenUi(Map<String, Object?> surface) {
    expandedOpenUiKey = '${surface['message_id']}:${surface['block_index']}';
    expandedOpenUiRevision++;
    notifyListeners();
  }

  bool canSubmitOpenUi(Map<String, Object?> surface) {
    final conversation = selectedConversation;
    return conversation != null &&
        !viewingSubSession &&
        !conversationAgentDeleted(conversation) &&
        selectedStudio == null &&
        conversation.status == RunStatus.completed &&
        conversation.runId == surface['run_id'] &&
        selectedAgentId == surface['agent_id'] &&
        surface['complete'] == true &&
        surface['submitted'] != true &&
        (surface['error']?.toString() ?? '').isEmpty;
  }

  void updateOpenUiDraft(
    Map<String, Object?> surface,
    Map<String, Object?> values,
  ) {
    surface['draft_values'] = values;
    _persist();
    notifyListeners();
  }

  Future<void> submitOpenUi(
    Map<String, Object?> surface,
    String action,
    Map<String, Object?> values,
  ) async {
    if (!canSubmitOpenUi(surface)) {
      throw StateError('This interface is not available for submission');
    }
    String label = action;
    final fieldLabels = <String, String>{};
    void find(Object? node) {
      if (node is! Map || node['props'] is! Map) return;
      final props = node['props'] as Map;
      if (props['name'] is String) {
        fieldLabels[props['name'] as String] =
            props['label']?.toString() ?? props['name'].toString();
      }
      if (node['component'] == 'Button' && props['action'] == action) {
        label = props['label']?.toString() ?? action;
      }
      if (props['children'] is List) {
        for (final child in props['children'] as List) {
          find(child);
        }
      }
    }

    find(surface['tree']);
    surface['submitted'] = true;
    surface['draft_values'] = values;
    _persist();
    await send(
      [
        label,
        for (final entry in values.entries)
          '${fieldLabels[entry.key] ?? entry.key}: ${entry.value}',
      ].join('\n'),
      openUiAction: {
        'surface_id': surface['surface_id'],
        'revision': surface['revision'],
        'action': action,
        'values': values,
      },
    );
  }

  Future<void> exportOpenUiDeck(Map<String, Object?> surface, bool dark) async {
    final location = await file_selector.getSaveLocation(
      suggestedName: 'sage-presentation.pptx',
    );
    if (location == null) return;
    final bytes = await _api.exportOpenUiDeck(surface, dark);
    await file_selector.XFile.fromData(
      bytes,
      mimeType:
          'application/vnd.openxmlformats-officedocument.presentationml.presentation',
      name: 'sage-presentation.pptx',
    ).saveTo(location.path);
  }

  void _applyOpenUiSurface(
    Conversation conversation,
    Map<String, Object?> surface,
  ) {
    final id = surface['message_id']?.toString() ?? '';
    if (id.isEmpty) return;
    var message = conversation.messages
        .where((value) => value.id == id)
        .firstOrNull;
    if (message == null) {
      message = ChatMessage(
        id: id,
        role: 'assistant',
        text: surface['message_text']?.toString() ?? '',
        sequence: (surface['source_sequence'] as num?)?.toInt() ?? 0,
      );
      conversation.messages.add(message);
    }
    final index = message.openUiSurfaces.indexWhere(
      (value) => value['block_index'] == surface['block_index'],
    );
    if (index >= 0) {
      final old = message.openUiSurfaces[index];
      if ((old['source_sequence'] as num? ?? 0) >
              (surface['source_sequence'] as num? ?? 0) &&
          surface['source_sequence'] != null) {
        return;
      }
      if (old['draft_values'] != null) {
        surface['draft_values'] = old['draft_values'];
      }
      if (surface['tree'] == null && surface['complete'] != true) {
        surface['tree'] = old['tree'];
      }
      message.openUiSurfaces[index] = surface;
    } else {
      message.openUiSurfaces.add(surface);
    }
    message.processOnly = false;
  }

  Future<BackgroundTaskPage> backgroundTasks({
    String? sessionId,
    String? cursor,
  }) => _api.listBackgroundTasks(sessionId: sessionId, cursor: cursor);

  Future<BackgroundTask> backgroundTask(String id) =>
      _api.getBackgroundTask(id);

  final _loadingWorkerEvents = <Conversation>{};

  Conversation? _observeBackgroundTaskRow(Conversation root, BackgroundTask task) {
    final sessionId = task.sessionId;
    if (sessionId == null || sessionId.isEmpty) return null;
    final child = _upsertSubSession(root, {
      'session': {'session_id': sessionId, 'parent_session_id': root.sessionId},
      'run': {'run_id': task.id, 'state': task.state},
      'invocation_mode': 'background_delegation',
      'parent_run_id': task.sourceRunId,
      'parent_tool_call_id': task.toolCallId,
      'task_name': task.title,
    });
    return child;
  }

  bool openBackgroundTaskSession(BackgroundTask task) {
    for (final entry in _conversations.entries) {
      for (final root in entry.value) {
        if (root.archived || root.sessionId != task.sourceSessionId) continue;
        final child = _observeBackgroundTaskRow(root, task);
        if (child == null) return false;
        selectSubSession(root.id, child.sessionId!, groupId: entry.key);
        return true;
      }
    }
    return false;
  }

  Future<void> loadBackgroundSessionEvents(
    Conversation child,
    BackgroundTask task,
  ) async {
    final sessionId = child.sessionId;
    if (sessionId == null ||
        !identical(selectedDisplayConversation, child) ||
        !_loadingWorkerEvents.add(child)) {
      return;
    }
    try {
      if (child.messages.isEmpty) {
        _syncSubSessionRunPresentation(
          child,
          {'run_id': child.runId},
          prompt: task.brief.isNotEmpty ? task.brief : task.title,
          status: child.status,
        );
      }
      const pageSize = 100;
      while (!_disposed &&
          identical(selectedDisplayConversation, child) &&
          (child.backgroundEventCursor == 0 || child.runSequence < task.cursor)) {
        final cursor = child.backgroundEventCursor;
        final page = await _api.getWorkerSessionEvents(
          sessionId,
          afterSequence: cursor,
          limit: pageSize,
        );
        if (_disposed || !identical(selectedDisplayConversation, child)) return;
        for (final event in page) {
          final sequence = (event['session_sequence'] as num?)?.toInt() ?? 0;
          if (sequence > child.backgroundEventCursor) {
            child.backgroundEventCursor = sequence;
          }
          if (event['run_id'] == child.runId) {
            _applyEvent(child, event, inspectingWorker: true);
          }
        }
        if (page.length < pageSize || child.backgroundEventCursor == cursor) break;
        notifyListeners();
      }
      // Approval data must come from the task record, including its revision.
      child.pendingInteraction = task.interaction;
      if (task.cursor >= child.runSequence) {
        child.backgroundTaskState = task.state;
        child.status = _backgroundRunStatus(task.state);
      }
      notifyListeners();
    } finally {
      _loadingWorkerEvents.remove(child);
    }
  }

  Future<void> updateBackgroundTask(String id, String text) =>
      _api.updateBackgroundTask(id, _newSessionId(), text);

  Future<void> stopBackgroundTask(String id) =>
      _api.stopBackgroundTask(id, _newSessionId());

  Future<void> replyBackgroundTask(
    BackgroundTask task,
    String decision, {
    String text = '',
    Map<String, Object?> payload = const {},
  }) => _api.replyBackgroundTask(
    task.id,
    decision,
    expected: task.interactionExpected,
    payload: {...payload, if (text.isNotEmpty) 'text': text},
  );

  Future<void> saveBackgroundArtifact(
    String taskId,
    String id,
    String name,
  ) async {
    final path = name.replaceAll('\\', '/').split('/').last;
    final location = await file_selector.getSaveLocation(suggestedName: path);
    if (location == null) return;
    final bytes = await _api.downloadBackgroundArtifact(taskId, id);
    await file_selector.XFile.fromData(bytes, name: path).saveTo(location.path);
  }

  void observeBackgroundDeliveries(
    Conversation conversation,
    List<BackgroundTask> tasks,
  ) {
    if (_disposed) return;
    final known = {for (final message in conversation.messages) message.id: message};
    var changed = false;
    for (final task in tasks) {
      final existing = conversation.subSessions.where(
        (child) => child.sessionId == task.sessionId,
      ).firstOrNull;
      if (task.sessionId != null &&
          (existing?.backgroundTaskState != task.state || existing?.title != task.title)) {
        changed = _observeBackgroundTaskRow(conversation, task) != null || changed;
        if (task.state == 'completed' && existing?.backgroundTaskState != task.state) {
          _scheduleWorkspaceRefresh(conversation);
        }
      }
      for (final id in task.hiddenDeliveryMessageIds) {
        final cached = known.remove(id);
        if (cached != null) {
          conversation.messages.remove(cached);
          changed = true;
        }
      }
      for (final message in task.deliveryMessages) {
        if (message.text.isEmpty) continue;
        final cached = known[message.id];
        if (cached != null) {
          if (cached.processOnly || cached.streaming || cached.interrupted ||
              cached.text != message.text) {
            cached
              ..text = message.text
              ..renderedText = message.text
              ..processOnly = false
              ..streaming = false
              ..interrupted = false;
            changed = true;
          }
          continue;
        }
        known[message.id] = message;
        final position = conversation.messages.indexWhere(
          (current) => current.createdAt.isAfter(message.createdAt),
        );
        if (position < 0) {
          conversation.messages.add(message);
        } else {
          conversation.messages.insert(position, message);
        }
        changed = true;
      }
      if (task.state == 'completed' &&
          task.deliveryRunId == conversation.runId &&
          conversation.status == RunStatus.failed &&
          (task.deliveryFinished || task.deliveryMessages.isNotEmpty)) {
        conversation.status = RunStatus.completed;
        changed = true;
      }
    }
    if (changed) {
      notifyListeners();
      _persist();
    }
    if (_isActive(conversation.status) ||
        _streams.containsKey(conversation.id)) {
      return;
    }
    final pending =
        tasks
            .where((task) => !task.deliveryFinished && task.deliveryMessages.isEmpty)
            .map((task) => task.deliveryRunId)
            .nonNulls
            .where((id) => id.compareTo(conversation.runId) > 0)
            .toList()
          ..sort();
    if (pending.isEmpty) return;
    conversation.runId = pending.first;
    conversation.runSequence = 0;
    conversation.previewSequence = 0;
    conversation.previewEpoch = null;
    conversation.status = RunStatus.starting;
    _subscribe(conversation);
    notifyListeners();
  }

  Future<void> _hydrateSelectedConversation() async {
    final root = selectedConversation;
    final displayed = selectedDisplayConversation;
    await Future.wait([
      if (displayed != null) _hydrateOpenUi(displayed),
      if (root != null) _hydrateSessionTree(root),
    ]);
  }

  Future<void> _restoreStartupActivity() async {
    await _reconnectRuns();
    if (_disposed) return;
    final roots = _conversations.values.expand((values) => values).toList();
    for (final root in roots) {
      if (_disposed) return;
      if (!root.archived && _treeHasActiveRun(root)) {
        await _hydrateSessionTree(root);
      }
    }
  }

  Future<void> _hydrateOpenUi(Conversation conversation) async {
    final sessionId = conversation.sessionId;
    if (sessionId == null || !_hydratingOpenUi.add(sessionId)) return;
    try {
      final surfaces = await _api.getOpenUiSurfaces(sessionId);
      if (_disposed ||
          conversation.archived ||
          conversation.sessionId != sessionId) {
        return;
      }
      for (final surface in surfaces) {
        _applyOpenUiSurface(conversation, surface);
      }
      if (surfaces.isNotEmpty) notifyListeners();
    } on Object {
      // The conversation remains usable if UI recovery fails.
    } finally {
      _hydratingOpenUi.remove(sessionId);
    }
  }

  Future<void> sendQuestionnaire(
    PendingInteraction questionnaire,
    String text,
  ) async {
    final conversation = selectedConversation;
    if (conversation == null ||
        conversation.status != RunStatus.completed ||
        !canSend) {
      return;
    }
    conversation.completedQuestionnaire ??= questionnaire;
    await send(text);
  }

  Future<void> send(
    String text, {
    Map<String, Object?>? openUiAction,
    List<ChatMessageContent> content = const [],
    List<String>? messageSkills,
  }) async {
    final conversation = selectedConversation;
    final prompt = text.trim();
    final structuredContent = content.isEmpty && prompt.isNotEmpty
        ? [ChatMessageContent.text(prompt)]
        : List<ChatMessageContent>.of(content);
    if (conversation == null ||
        viewingSubSession ||
        conversationAgentDeleted(conversation) ||
        (prompt.isEmpty &&
            !structuredContent.any((part) => part.isReference)) ||
        selectedAgentId.isEmpty) {
      return;
    }
    final previousQuestionnaire = conversation.completedQuestionnaire;
    final selectedAttachments = List<UploadedAttachment>.of(attachments);
    if (conversation.status == RunStatus.running ||
        conversation.status == RunStatus.starting ||
        conversation.status == RunStatus.suspending) {
      _attachments[conversation.id] = [];
      notifyListeners();
      await steer(prompt, content: structuredContent);
      return;
    }
    final pendingFork =
        (conversation.sessionId == null || conversation.sessionId!.isEmpty) &&
        (conversation.parentSessionId ?? '').isNotEmpty &&
        (conversation.parentRunId ?? '').isNotEmpty &&
        conversation.forkBaseSessionRevision != null;
    if (!pendingFork &&
        (conversation.sessionId == null || conversation.sessionId!.isEmpty)) {
      conversation.sessionId = _newSessionId();
    }
    conversation.agentId = selectedAgentId;
    final draftSkills = preferredSkills;
    final cachedRequest = previousQuestionnaire?.payload['_start_request'];
    final requestSessionId = pendingFork
        ? conversation.parentSessionId
        : conversation.sessionId;
    final currentMessage = {
      'role': 'user',
      'text': prompt,
      'content': [for (final part in structuredContent) part.toJson()],
    };
    final retryingSameRequest =
        cachedRequest is Map &&
        cachedRequest['agent_id'] == selectedAgentId &&
        cachedRequest['session_id'] == requestSessionId &&
        jsonEncode(cachedRequest['messages']) == jsonEncode([currentMessage]);
    final sentSkills = List<String>.unmodifiable(
      retryingSameRequest
          ? (cachedRequest['preferred_skills'] as List? ?? []).whereType<String>()
          : (messageSkills ?? (draftSkills.toList()..sort())).where(
              (name) => name != 'sage-openui',
            ),
    );
    final userMessage = ChatMessage(
      id: _id('message'),
      role: 'user',
      text: prompt,
      content: structuredContent,
      preferredSkills: sentSkills,
    );
    conversation.messages.add(userMessage);
    conversation.processPanels.add(
      RuntimeProcessPanel(
        id: _id('process'),
        anchorMessageId: userMessage.id,
        startedAt: DateTime.now(),
      ),
    );
    if (conversation.title == '新会话') {
      final titleSource = prompt.isNotEmpty
          ? prompt
          : structuredContent
                    .where((part) => part.isReference)
                    .map((part) => part.fileName)
                    .firstOrNull ??
                '';
      conversation.title = titleSource.length > 28
          ? '${titleSource.substring(0, 28)}…'
          : titleSource;
    }
    conversation.status = RunStatus.starting;
    conversation.thinking = false;
    conversation.pendingInteraction = null;
    _attachments[conversation.id] = [];
    notifyListeners();
    _persist();
    final body = <String, Object?>{
      'agent_id': selectedAgentId,
      'response_language': settings.language == 'system'
          ? PlatformDispatcher.instance.locale.languageCode
          : settings.language,
      'messages': [currentMessage],
      'session_id': ?requestSessionId,
      if (pendingFork) 'session_concurrency_mode': 'fork',
      if (pendingFork)
        'base_session_revision': conversation.forkBaseSessionRevision,
      if (pendingFork) 'fork_source_run_id': conversation.parentRunId,
      if (selectedGroup.workspaceId.isNotEmpty)
        'workspace_id': selectedGroup.workspaceId,
      'preferred_skills': sentSkills,
      if (!structuredContent.any((part) => part.isReference) &&
          selectedAttachments.isNotEmpty)
        'attachment_paths': [
          for (final value in selectedAttachments) value.virtualPath,
        ],
      'ui_preference': conversation.preferInteractiveUi
          ? 'interactive'
          : 'auto',
      'approval_mode': conversation.approvalMode.wireValue,
      'invocation_mode': conversation.invocationMode.wireValue,
      'openui_action': ?openUiAction,
      'idempotency_key': openUiAction == null
          ? _id('desktop')
          : 'openui:${openUiAction['surface_id']}:${openUiAction['revision']}',
    };
    if (previousQuestionnaire != null) {
      if (retryingSameRequest) {
        body
          ..clear()
          ..addAll(cachedRequest.cast<String, Object?>());
      }
      conversation.completedQuestionnaire = PendingInteraction(
        id: previousQuestionnaire.id,
        type: previousQuestionnaire.type,
        allowedDecisions: previousQuestionnaire.allowedDecisions,
        payload: {...previousQuestionnaire.payload, '_start_request': body},
      );
      _persist();
    }
    _listen(
      conversation,
      _api.startRun(body),
      onStartAccepted: () {
        if (messageSkills == null) draftSkills.removeAll(sentSkills);
        if (previousQuestionnaire != null) {
          conversation.completedQuestionnaire = null;
          error = null;
        }
      },
      onStartFailure: previousQuestionnaire == null
          ? null
          : () {
              // No acceptance frame was received. Keep the same request for a retry;
              // the server's idempotency key reconciles a lost acceptance response.
              conversation.status = RunStatus.completed;
              conversation.thinking = false;
              conversation.messages.removeWhere(
                (message) => message.id == userMessage.id,
              );
              conversation.processPanels.removeWhere(
                (panel) => panel.anchorMessageId == userMessage.id,
              );
            },
    );
  }

  void setPreferInteractiveUi(bool enabled) {
    final conversation = composerConversation;
    if (conversation == null ||
        {
          RunStatus.starting,
          RunStatus.running,
          RunStatus.suspending,
          RunStatus.suspended,
        }.contains(conversation.status)) {
      return;
    }
    conversation.preferInteractiveUi = enabled;
    notifyListeners();
    _persist();
  }

  void setApprovalMode(ApprovalMode mode) {
    final conversation = composerConversation;
    if (conversation == null ||
        {
          RunStatus.starting,
          RunStatus.running,
          RunStatus.suspending,
          RunStatus.suspended,
        }.contains(conversation.status)) {
      return;
    }
    conversation.approvalMode = mode;
    notifyListeners();
    _persist();
  }

  void setInvocationMode(InvocationMode mode) {
    final conversation = composerConversation;
    if (conversation == null ||
        {
          RunStatus.starting,
          RunStatus.running,
          RunStatus.suspending,
          RunStatus.suspended,
        }.contains(conversation.status)) {
      return;
    }
    conversation.invocationMode = mode;
    notifyListeners();
    _persist();
  }

  Future<void> pause() async {
    final value = selectedDisplayConversation;
    if (value == null || value.runId.isEmpty) return;
    value.status = RunStatus.suspending;
    notifyListeners();
    try {
      await _api.pause(value.runId);
    } on Object catch (exception) {
      value.status = RunStatus.running;
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> resume() async {
    final value = selectedDisplayConversation;
    if (value == null || value.runId.isEmpty) return;
    value.status = RunStatus.running;
    value.pendingInteraction = null;
    notifyListeners();
    try {
      await _api.resume(value.runId);
      _subscribe(value);
    } on Object catch (exception) {
      value.status = RunStatus.suspended;
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> cancel() async {
    final value = selectedDisplayConversation;
    if (value == null || value.runId.isEmpty) return;
    try {
      await _api.cancel(value.runId);
      await _refreshConversationSnapshot(value);
      if (_isTerminal(value.status)) {
        await _streams.remove(value.id)?.cancel();
      }
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> steer(
    String text, {
    List<ChatMessageContent> content = const [],
  }) async {
    final value = selectedConversation;
    final prompt = text.trim();
    final structuredContent = content.isEmpty && prompt.isNotEmpty
        ? [ChatMessageContent.text(prompt)]
        : List<ChatMessageContent>.of(content);
    if (value == null ||
        value.runId.isEmpty ||
        value.turnId.isEmpty ||
        (prompt.isEmpty &&
            !structuredContent.any((part) => part.isReference))) {
      return;
    }
    final runId = value.runId;
    try {
      await _api.steer(runId, value.turnId, prompt, content: structuredContent);
      final message = ChatMessage(
        id: _id('steer'),
        role: 'user',
        text: prompt,
        content: structuredContent,
      );
      final now = DateTime.now();
      // A steer stays in the same Run, but starts a new visible timeline
      // segment. Keep earlier work in place, including in-flight tool calls.
      for (final panel in value.processPanels) {
        if (panel.runId == runId && panel.running) {
          panel.running = false;
          panel.completedAt = now;
        }
      }
      value.messages.add(message);
      value.processPanels.add(
        RuntimeProcessPanel(
          id: message.id,
          anchorMessageId: message.id,
          startedAt: now,
          runId: runId,
          running: value.runId == runId && value.status == RunStatus.running,
        ),
      );
      notifyListeners();
      _persist();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
    }
  }

  Future<void> replyInteraction(
    String decision, {
    String text = '',
    Map<String, Object?> payload = const {},
  }) => _replyInteractionFor(
    selectedConversation,
    decision,
    text: text,
    payload: payload,
  );

  Future<void> replyDisplayInteraction(
    String decision, {
    String text = '',
    Map<String, Object?> payload = const {},
  }) => _replyInteractionFor(
    selectedDisplayConversation,
    decision,
    text: text,
    payload: payload,
  );

  Future<void> _replyInteractionFor(
    Conversation? value,
    String decision, {
    String text = '',
    Map<String, Object?> payload = const {},
  }) async {
    final interaction = value?.pendingInteraction;
    if (value == null || interaction == null) return;
    final approvingPlan =
        interaction.payload['tool_name']?.toString() == 'goal_submit' &&
        interaction.payload['risk_category']?.toString() == 'plan_approval' &&
        {'approve', 'approve_once', 'approve_and_remember'}.contains(decision);
    try {
      if (approvingPlan && payload['execute_plan'] == true) {
        final planPanel = value.processPanels
            .where((panel) => panel.runId == value.runId)
            .firstOrNull;
        final planMessage = value.messages
            .where((message) => message.id == planPanel?.anchorMessageId)
            .firstOrNull;
        final language = settings.language == 'system'
            ? PlatformDispatcher.instance.locale.languageCode
            : settings.language;
        final prompt = SageLocalizations(
          Locale(language),
        ).text('plan.executionPrompt');
        final group = groups
            .where((group) => group.conversations.contains(value))
            .firstOrNull;
        value.pendingPlanExecution = {
          'plan_run_id': value.runId,
          'request': {
            'agent_id': value.agentId.isNotEmpty
                ? value.agentId
                : selectedAgentId,
            'session_id': value.sessionId,
            if (group != null && group.workspaceId.isNotEmpty)
              'workspace_id': group.workspaceId,
            'response_language': language,
            'messages': [
              {
                'role': 'user',
                'text': prompt,
                'content': [ChatMessageContent.text(prompt).toJson()],
              },
            ],
            'preferred_skills': planMessage?.preferredSkills ?? const <String>[],
            'ui_preference': value.preferInteractiveUi ? 'interactive' : 'auto',
            'approval_mode': value.approvalMode.wireValue,
            'invocation_mode': 'goal',
            'idempotency_key': 'desktop-plan-execute:${value.runId}',
          },
        };
        // Save intent before approval so a restart cannot lose the handoff.
        await _saveConversations();
      } else if (decision == 'deny' || decision == 'cancel') {
        value.pendingPlanExecution = null;
      }
      await _api.replyInteraction(
        value.runId,
        interactionId: interaction.id,
        decision: decision,
        payload: {
          ...(Map<String, Object?>.of(payload)..remove('execute_plan')),
          if (text.trim().isNotEmpty) 'text': text.trim(),
        },
      );
      final interactionAgentId = value.agentId.isNotEmpty
          ? value.agentId
          : selectedAgentId;
      if (decision == 'approve_and_remember' &&
          interactionAgentId.isNotEmpty &&
          agentConfiguration?.id == interactionAgentId) {
        try {
          agentConfiguration = await _api.getAgentConfiguration(
            interactionAgentId,
          );
        } on Object {
          // The approval has already succeeded; refresh lazily in settings.
        }
      }
      if (approvingPlan) value.invocationMode = InvocationMode.goal;
      _planFeedbackDrafts.remove(interaction.id);
      value.pendingInteraction = null;
      value.status = RunStatus.running;
      notifyListeners();
      _persist();
      _subscribe(value);
    } on Object catch (exception) {
      try {
        await _refreshConversationSnapshot(value);
      } on Object {
        // Preserve the original interaction error if reconciliation also fails.
      }
      error = value.pendingInteraction?.id == interaction.id
          ? exception.toString()
          : '任务状态已变化，此审批请求已失效';
      notifyListeners();
    }
  }

  void _listen(
    Conversation conversation,
    Stream<Map<String, Object?>> stream, {
    VoidCallback? onStartAccepted,
    VoidCallback? onStartFailure,
  }) {
    var accepted = false;
    unawaited(_streams.remove(conversation.id)?.cancel());
    late final StreamSubscription<Map<String, Object?>> subscription;
    subscription = stream.listen(
      (event) {
        if (!accepted &&
            (event['kind'] == 'stream.opened' || event['run_id'] != null)) {
          accepted = true;
          onStartAccepted?.call();
        }
        _reconnectAttempts[conversation.id] = 0;
        _applyEvent(conversation, event);
      },
      onError: (Object exception, StackTrace _) {
        if (!identical(_streams[conversation.id], subscription)) return;
        _streams.remove(conversation.id);
        if (_disposed) return;
        conversation.thinking = false;
        error = exception.toString();
        if (!accepted && onStartFailure != null) {
          onStartFailure();
        } else if (conversation.runId.isEmpty) {
          _applyTerminalState(
            conversation,
            RunStatus.failed,
            failureMessage: _runFailureText(exception),
          );
        } else if (_isActive(conversation.status)) {
          unawaited(_recoverStream(conversation));
        }
        notifyListeners();
        _persist();
      },
      onDone: () {
        if (!identical(_streams[conversation.id], subscription)) return;
        _streams.remove(conversation.id);
        if (!_disposed && !accepted && onStartFailure != null) {
          onStartFailure();
          notifyListeners();
          _persist();
          return;
        }
        if (!_disposed &&
            !_startingApprovedPlans.contains(conversation.id) &&
            conversation.runId.isNotEmpty &&
            _isActive(conversation.status)) {
          unawaited(_recoverStream(conversation));
        }
        _persist();
      },
      cancelOnError: true,
    );
    _streams[conversation.id] = subscription;
  }

  String _runFailureText(Object exception) {
    final message = exception.toString();
    if (exception is! SageApiException) return message;
    final diagnostic =
        exception.metadata['diagnostic_message']?.toString().trim() ?? '';
    if (diagnostic.isEmpty || message.contains(diagnostic)) return message;
    return '$message\n$diagnostic';
  }

  bool _isActive(RunStatus status) => {
    RunStatus.starting,
    RunStatus.running,
    RunStatus.suspending,
  }.contains(status);

  bool _isTerminal(RunStatus status) => {
    RunStatus.completed,
    RunStatus.failed,
    RunStatus.cancelled,
  }.contains(status);

  Future<void> _refreshConversationSnapshot(Conversation conversation) async {
    final snapshot = await _api.getRun(conversation.runId);
    _applySnapshot(conversation, snapshot);
    notifyListeners();
    _persist();
  }

  Future<void> _recoverStream(Conversation conversation) async {
    if (_disposed || !_recoveringStreams.add(conversation.id)) return;
    var retry = false;
    try {
      final attempt = (_reconnectAttempts[conversation.id] ?? 0) + 1;
      _reconnectAttempts[conversation.id] = attempt;
      final delaySeconds = attempt > 4 ? 8 : 1 << (attempt - 1);
      await Future<void>.delayed(Duration(seconds: delaySeconds));
      if (_disposed || !_isActive(conversation.status)) return;
      final snapshot = await _api.getRun(conversation.runId);
      final remoteSequence = _snapshotRunSequence(snapshot);
      _applySnapshot(conversation, snapshot);
      notifyListeners();
      _persist();
      if (remoteSequence > conversation.runSequence ||
          _isActive(conversation.status)) {
        _subscribe(conversation);
      }
    } on Object catch (exception) {
      if (_disposed) return;
      error = exception.toString();
      notifyListeners();
      retry = _isActive(conversation.status);
    } finally {
      _recoveringStreams.remove(conversation.id);
    }
    if (retry) unawaited(_recoverStream(conversation));
  }

  void _subscribe(Conversation conversation) {
    if (conversation.runId.isEmpty || _streams.containsKey(conversation.id)) {
      return;
    }
    _listen(
      conversation,
      _api.subscribeRun(
        conversation.runId,
        afterSequence: conversation.runSequence,
        previewSequence: conversation.previewSequence,
        previewEpoch: conversation.previewEpoch,
      ),
    );
  }

  Future<void> _reconnectRuns() async {
    final conversations = _conversations.values
        .expand((values) => values)
        .toList();
    for (final conversation in conversations) {
      if (_disposed) return;
      if (conversation.archived) continue;
      if (conversation.runId.isEmpty ||
          (conversation.pendingPlanExecution == null &&
              !{
                RunStatus.starting,
                RunStatus.running,
                RunStatus.suspending,
                RunStatus.suspended,
              }.contains(conversation.status))) {
        continue;
      }
      final runId = conversation.runId;
      try {
        final snapshot = await _api.getRun(runId);
        if (_disposed) return;
        if (conversation.archived || conversation.runId != runId) continue;
        final remoteSequence = _snapshotRunSequence(snapshot);
        _applySnapshot(conversation, snapshot);
        if (remoteSequence > conversation.runSequence ||
            conversation.status == RunStatus.running ||
            conversation.status == RunStatus.starting ||
            conversation.status == RunStatus.suspending) {
          _subscribe(conversation);
        }
      } on Object catch (_) {
        if (!_disposed &&
            !conversation.archived &&
            conversation.runId == runId) {
          conversation.status = RunStatus.failed;
        }
      }
    }
    if (!_disposed) notifyListeners();
  }

  void _applyEvent(
    Conversation conversation,
    Map<String, Object?> event, {
    bool inspectingWorker = false,
  }) {
    if (event['kind'] == 'openui.updated') {
      final surface = event['surface'];
      if (surface is Map) {
        _applyOpenUiSurface(conversation, surface.cast<String, Object?>());
      }
      return;
    }
    if (event['kind'] == 'stream.opened') {
      final handle = event['handle'];
      if (handle is Map) {
        final runId = handle['run_id']?.toString() ?? conversation.runId;
        if (runId != conversation.runId) {
          conversation.previewSequence = 0;
          conversation.previewEpoch = null;
        }
        conversation.runId = runId;
        _acknowledgeStudioRun(conversation);
        if (conversation.pendingPlanExecution != null &&
            conversation.runId !=
                conversation.pendingPlanExecution!['plan_run_id']) {
          conversation.pendingPlanExecution = null;
        }
        conversation.sessionId = handle['session_id']?.toString();
        conversation.runSequence =
            ((handle['event_cursor'] as Map?)?['run_sequence'] as num?)
                ?.toInt() ??
            conversation.runSequence;
      }
      if (conversation.runId.isNotEmpty) {
        _activeProcessPanel(conversation).runId = conversation.runId;
      }
      conversation.status = RunStatus.starting;
      _subscribeSessionTree(conversation);
      notifyListeners();
      _persist();
      return;
    }
    final type = event['type']?.toString() ?? '';
    final sequence = (event['run_sequence'] as num?)?.toInt() ?? 0;
    final occurredAt = DateTime.tryParse(
      event['occurred_at']?.toString() ?? '',
    );
    final previewSequence = (event['preview_sequence'] as num?)?.toInt();
    final previewEpoch = event['preview_epoch']?.toString();
    if (previewSequence != null && previewEpoch != null) {
      if (conversation.previewEpoch == previewEpoch &&
          previewSequence <= conversation.previewSequence) {
        return;
      }
      conversation.previewEpoch = previewEpoch;
      conversation.previewSequence = previewSequence;
    } else {
      if (sequence <= conversation.runSequence) return;
      conversation.runSequence = sequence;
    }
    conversation.runId = event['run_id']?.toString() ?? conversation.runId;
    conversation.sessionId = event['session_id']?.toString();
    conversation.turnId = event['turn_id']?.toString() ?? conversation.turnId;
    conversation.runtimeEvents.add(event);
    if (conversation.runtimeEvents.length > 300) {
      conversation.runtimeEvents.removeRange(0, 50);
    }
    final data = event['data'];
    final eventData = data is Map
        ? data.cast<String, Object?>()
        : const <String, Object?>{};
    if (type == 'step.retry_scheduled') {
      final recoveryError = eventData['error'];
      final metadata = recoveryError is Map ? recoveryError['metadata'] : null;
      final recovery = metadata is Map ? metadata['recovery'] : null;
      if (recovery is Map) {
        conversation.modelRecoveryNotice = recovery['action'] == 'retry_same_request'
            ? '模型服务暂时不可用，正在重试'
            : '正在修正模型输出';
      }
    } else if ({'message.delta', 'step.completed', 'step.recovery_completed', 'run.completed', 'run.failed', 'run.cancelled'}.contains(type)) {
      conversation.modelRecoveryNotice = null;
    }
    if (type == 'reasoning.started' || type == 'reasoning.delta') {
      conversation.thinking = true;
    } else if (type == 'reasoning.completed' ||
        type == 'message.delta' ||
        type == 'message.completed' ||
        type.startsWith('tool.') ||
        type == 'interaction.requested' ||
        type == 'run.suspend_requested' ||
        type == 'run.suspended' ||
        type == 'run.completed' ||
        type == 'run.cancelled' ||
        type == 'run.failed') {
      conversation.thinking = false;
    }
    if (type == 'message.delta') {
      _appendDelta(
        conversation,
        event,
        eventData['delta'],
        displayInConversation: eventData['display_in_conversation'] == true,
      );
    } else if (type == 'message.completed') {
      _completeMessage(conversation, eventData, sequence: sequence);
    } else if (type == 'item.completed') {
      final item = eventData['item'];
      if (item is Map && item['visibility'] == 'public' && {'cancelled', 'suspended', 'failed'}.contains(item['status'])) {
        _completeMessage(conversation, eventData, sequence: sequence);
      }
      _trackToolResult(conversation, eventData);
    } else if (type == 'turn.started') {
      conversation.status = RunStatus.running;
    } else if (type == 'continuation.decided') {
      final details = eventData['details'];
      final questionnaire = details is Map ? details['questionnaire'] : null;
      if (eventData['action'] == 'complete_run' && questionnaire is Map) {
        conversation.completedQuestionnaire = PendingInteraction(
          id: 'questionnaire:${conversation.runId}:$sequence',
          type: 'questionnaire',
          allowedDecisions: const ['submit'],
          payload: questionnaire.cast<String, Object?>(),
        );
      }
    } else if (type == 'interaction.requested') {
      conversation.pendingInteraction = PendingInteraction.fromJson(eventData);
    } else if (type == 'run.suspend_requested') {
      conversation.status = RunStatus.suspending;
    } else if (type == 'run.suspended') {
      conversation.status = RunStatus.suspended;
      _pauseProcessPanel(conversation, pausedAt: occurredAt);
      if (!inspectingWorker && conversation.pendingInteraction == null) {
        unawaited(_hydrateInteraction(conversation));
      }
    } else if (type == 'run.resumed') {
      conversation.status = RunStatus.running;
      conversation.pendingInteraction = null;
      _resumeProcessPanel(conversation, resumedAt: occurredAt);
    } else if (type == 'run.completed') {
      _applyTerminalState(
        conversation,
        RunStatus.completed,
        promoteFinal: true,
        completedAt: occurredAt,
      );
    } else if (type == 'run.cancelled') {
      _applyTerminalState(
        conversation,
        RunStatus.cancelled,
        completedAt: occurredAt,
      );
    } else if (type == 'run.failed') {
      final rawError = eventData['error'];
      final message = rawError is Map ? rawError['message']?.toString() : null;
      _applyTerminalState(
        conversation,
        RunStatus.failed,
        completedAt: occurredAt,
        failureMessage: message ?? '',
      );
      if (!inspectingWorker && message != null) error = message;
    }
    if (!inspectingWorker && _shouldRefreshWorkspace(type)) {
      _scheduleWorkspaceRefresh(conversation);
    }
    _trackActivity(
      conversation,
      type,
      eventData,
      sequence: sequence,
      occurredAt: occurredAt,
    );
    if (inspectingWorker) return;
    notifyListeners();
    _persistRuntimeActivity();
    if ({'run.completed', 'run.failed', 'run.cancelled'}.contains(type)) {
      unawaited(_syncStudioExecution(conversation));
    }
  }

  bool _shouldRefreshWorkspace(String eventType) =>
      eventType == 'tool.call.succeeded' ||
      eventType == 'tool.call.failed' ||
      eventType == 'tool.call.cancelled' ||
      eventType == 'run.completed' ||
      eventType == 'run.failed' ||
      eventType == 'run.cancelled';

  void _scheduleWorkspaceRefresh(Conversation conversation) {
    if (selectedConversationId != conversation.id) return;
    _workspaceRefreshTimer?.cancel();
    _workspaceRefreshTimer = Timer(const Duration(milliseconds: 120), () {
      if (_disposed || selectedConversationId != conversation.id) return;
      unawaited(refreshFiles());
    });
  }

  void _appendDelta(
    Conversation conversation,
    Map<String, Object?> event,
    Object? delta, {
    bool displayInConversation = false,
  }) {
    final text = delta is String ? delta : delta?.toString() ?? '';
    if (text.isEmpty) return;
    final id =
        event['item_id']?.toString() ?? 'assistant:${conversation.runId}';
    final existing = conversation.messages
        .where((value) => value.id == id)
        .firstOrNull;
    if (existing == null) {
      final message = ChatMessage(
        id: id,
        role: 'assistant',
        text: text,
        streaming: true,
        processOnly: !displayInConversation,
        sequence: (event['run_sequence'] as num?)?.toInt() ?? 0,
      );
      conversation.messages.add(message);
      _queueTextReveal(
        message,
        revealPrefix: text.runes.length > _largeStreamingDeltaThreshold,
      );
    } else {
      final deltaIsLarge = text.runes.length > _largeStreamingDeltaThreshold;
      existing.text += text;
      if (!_pendingTextReveals.contains(existing) && !deltaIsLarge) {
        existing.renderedText = existing.text;
      }
      // Keep even an already-rendered small delta in the queue for one frame.
      // If more deltas arrive in the same frame, they will be drained smoothly
      // instead of being coalesced into one visible jump.
      _queueTextReveal(existing);
      existing.streaming = true;
      existing.processOnly =
          !displayInConversation && existing.openUiSurfaces.isEmpty;
    }
  }

  void _queueTextReveal(ChatMessage message, {bool revealPrefix = false}) {
    if (revealPrefix) {
      final runes = message.text.runes.toList(growable: false);
      message.renderedText = String.fromCharCodes(
        runes.take(min(2, runes.length)),
      );
    }
    _pendingTextReveals.add(message);
    _streamingTextRevealTimer ??= Timer.periodic(
      _streamingTextRevealInterval,
      (_) => _revealPendingText(),
    );
  }

  void _revealPendingText() {
    if (_disposed) return;
    var changed = false;
    for (final message in List<ChatMessage>.of(_pendingTextReveals)) {
      if (message.renderedText == message.text) {
        _pendingTextReveals.remove(message);
        continue;
      }
      if (!message.text.startsWith(message.renderedText)) {
        message.renderedText = message.text;
        _pendingTextReveals.remove(message);
        changed = true;
        continue;
      }
      final targetRunes = message.text.runes.toList(growable: false);
      final visibleCount = message.renderedText.runes.length;
      final remaining = targetRunes.length - visibleCount;
      final step = switch (remaining) {
        > 240 => 8,
        > 120 => 4,
        > 48 => 2,
        _ => 1,
      };
      final nextCount = min(targetRunes.length, visibleCount + step);
      message.renderedText = String.fromCharCodes(targetRunes.take(nextCount));
      if (nextCount == targetRunes.length) {
        _pendingTextReveals.remove(message);
      }
      changed = true;
    }
    if (_pendingTextReveals.isEmpty) {
      _streamingTextRevealTimer?.cancel();
      _streamingTextRevealTimer = null;
    }
    if (changed && !_disposed) notifyListeners();
  }

  void _completeMessage(
    Conversation conversation,
    Map<String, Object?> data, {
    required int sequence,
  }) {
    final rawItem = data['item'];
    if (rawItem is! Map) return;
    final item = rawItem.cast<String, Object?>();
    final rawMessage = item['data'];
    if (rawMessage is! Map || rawMessage['kind'] != 'message') return;
    final role = rawMessage['role']?.toString() ?? 'assistant';
    if (role != 'assistant') return;
    final id = item['item_id']?.toString() ?? _id('assistant');
    final text = _textFromContent(rawMessage['content']);
    final displayInConversation = data['display_in_conversation'] == true;
    final interrupted = {'cancelled', 'suspended', 'failed'}.contains(item['status']);
    final existing = conversation.messages
        .where((value) => value.id == id)
        .firstOrNull;
    if (existing == null && text.trim().isEmpty) return;
    if (existing == null) {
      conversation.messages.add(
        ChatMessage(
          id: id,
          role: role,
          text: text,
          interrupted: interrupted,
          processOnly: !displayInConversation,
          sequence: sequence,
        ),
      );
    } else {
      if (text.isNotEmpty) {
        existing.text = text;
        if (_pendingTextReveals.contains(existing)) {
          if (!text.startsWith(existing.renderedText)) {
            existing.renderedText = text;
            _pendingTextReveals.remove(existing);
          }
        } else {
          existing.renderedText = text;
        }
      }
      existing.streaming = false;
      existing.interrupted = interrupted;
      existing.processOnly =
          !displayInConversation && existing.openUiSurfaces.isEmpty;
    }
  }

  String _textFromContent(Object? content) {
    if (content is! List) return '';
    return [
      for (final block in content)
        if (block is Map && block['kind'] == 'text')
          block['text']?.toString() ?? '',
    ].join();
  }

  void _finishStreamingMessages(Conversation conversation) {
    for (final message in conversation.messages) {
      message.streaming = false;
    }
  }

  void _trackActivity(
    Conversation conversation,
    String type,
    Map<String, Object?> data, {
    required int sequence,
    DateTime? occurredAt,
  }) {
    if (!type.startsWith('tool.') && !type.startsWith('flow.')) return;
    final id =
        data['tool_call_id']?.toString() ?? data['node_id']?.toString() ?? type;
    final terminal =
        type.endsWith('.succeeded') ||
        type.endsWith('.failed') ||
        type.endsWith('.cancelled') ||
        type.endsWith('.completed');
    // A tool started before a steer must finish in its original segment.
    final panel =
        conversation.processPanels.reversed
            .where(
              (panel) =>
                  panel.runId == conversation.runId &&
                  panel.activities.any((activity) => activity.id == id),
            )
            .firstOrNull ??
        _activeProcessPanel(conversation);
    final existing = panel.activities
        .where((value) => value.id == id)
        .firstOrNull;
    final rawArguments = data['arguments'];
    final arguments = rawArguments is Map
        ? rawArguments.cast<String, Object?>()
        : const <String, Object?>{};
    if (existing == null) {
      panel.activities.add(
        RuntimeActivity(
          id: id,
          label: data['tool_name']?.toString() ?? type,
          active: !terminal,
          failed: type.endsWith('.failed'),
          arguments: arguments,
          sequence: sequence,
          startedAt: occurredAt,
          completedAt: terminal ? occurredAt ?? DateTime.now() : null,
        ),
      );
      return;
    }
    existing.active = !terminal;
    existing.failed = type.endsWith('.failed');
    if (arguments.isNotEmpty) existing.arguments = arguments;
    if (terminal) existing.completedAt = occurredAt ?? DateTime.now();
  }

  RuntimeProcessPanel _activeProcessPanel(Conversation conversation) {
    final running = conversation.processPanels
        .where((value) => value.running)
        .lastOrNull;
    if (running != null) return running;
    final sameRun = conversation.processPanels
        .where(
          (value) =>
              conversation.runId.isNotEmpty &&
              value.runId == conversation.runId,
        )
        .lastOrNull;
    if (sameRun != null) return sameRun;
    final anchor = conversation.messages
        .where((value) => value.role == 'user')
        .lastOrNull;
    final panel = RuntimeProcessPanel(
      id: _id('process'),
      anchorMessageId: anchor?.id ?? '',
      startedAt: DateTime.now(),
      runId: conversation.runId,
    );
    conversation.processPanels.add(panel);
    return panel;
  }

  void _finishProcessPanel(
    Conversation conversation, {
    bool promoteFinal = false,
    DateTime? completedAt,
    bool failed = false,
    String failureMessage = '',
  }) {
    final panel =
        conversation.processPanels.where((value) => value.running).lastOrNull ??
        (promoteFinal ? conversation.processPanels.lastOrNull : null);
    if (panel == null) return;
    if (promoteFinal && !_hasValidatedQuestionnaireResult(panel)) {
      final anchorIndex = conversation.messages.indexWhere(
        (value) => value.id == panel.anchorMessageId,
      );
      final finalMessage = conversation.messages
          .skip(anchorIndex < 0 ? 0 : anchorIndex + 1)
          .where((value) => value.role == 'assistant')
          .lastOrNull;
      if (finalMessage != null) finalMessage.processOnly = false;
    }
    panel.running = false;
    panel.completedAt = completedAt ?? DateTime.now();
    if (failed) {
      panel.failed = true;
      if (failureMessage.isNotEmpty) panel.failureMessage = failureMessage;
    }
    for (final segment in conversation.processPanels.where(
      (value) => value.runId == panel.runId,
    )) {
      for (final activity in segment.activities.where(
        (value) => value.active,
      )) {
        activity.active = false;
        activity.completedAt = completedAt ?? DateTime.now();
      }
    }
  }

  bool _hasValidatedQuestionnaireResult(RuntimeProcessPanel panel) {
    for (final activity in panel.activities) {
      if (activity.label.trim().toLowerCase() != 'questionnaire_async' ||
          activity.failed ||
          activity.result.trim().isEmpty) {
        continue;
      }
      Object? decoded;
      try {
        decoded = jsonDecode(activity.result);
      } on FormatException {
        continue;
      }
      if (decoded is Map &&
          decoded['success'] == true &&
          decoded['validation_passed'] == true &&
          decoded['questions'] is List &&
          (decoded['questions'] as List).isNotEmpty) {
        return true;
      }
    }
    return false;
  }

  void _pauseProcessPanel(Conversation conversation, {DateTime? pausedAt}) {
    final panel = conversation.processPanels
        .where((value) => value.running)
        .lastOrNull;
    if (panel == null) return;
    panel.running = false;
    panel.completedAt = pausedAt ?? DateTime.now();
  }

  void _resumeProcessPanel(Conversation conversation, {DateTime? resumedAt}) {
    final panel = conversation.processPanels
        .where(
          (value) =>
              conversation.runId.isNotEmpty &&
              value.runId == conversation.runId,
        )
        .lastOrNull;
    if (panel == null || panel.running) return;
    final resumeTime = resumedAt ?? DateTime.now();
    final frozenAt = panel.completedAt;
    if (frozenAt != null) {
      final activeElapsed = frozenAt.difference(panel.startedAt);
      panel.startedAt = resumeTime.subtract(activeElapsed);
    }
    panel.completedAt = null;
    panel.running = true;
    panel.failed = false;
    panel.failureMessage = '';
  }

  void _trackToolResult(Conversation conversation, Map<String, Object?> data) {
    final rawItem = data['item'];
    if (rawItem is! Map) return;
    final item = rawItem.cast<String, Object?>();
    final rawValue = item['data'];
    if (rawValue is! Map) return;
    final value = rawValue.cast<String, Object?>();
    if (value['kind']?.toString() != 'tool_result') return;
    final callId = value['tool_call_id']?.toString() ?? '';
    if (callId.isEmpty) return;
    for (final panel in conversation.processPanels.reversed) {
      final activity = panel.activities
          .where((entry) => entry.id == callId)
          .firstOrNull;
      if (activity == null) continue;
      activity.result = _toolResultText(value['content']);
      activity.active = false;
      activity.failed = value['error'] != null;
      activity.completedAt ??= DateTime.now();
      conversation.resetCompletedGoalMode();
      return;
    }
  }

  String _toolResultText(Object? content) {
    if (content is! List) return content?.toString() ?? '';
    final values = <String>[];
    for (final rawBlock in content) {
      if (rawBlock is! Map) continue;
      final block = rawBlock.cast<String, Object?>();
      final kind = block['kind']?.toString() ?? '';
      final value = switch (kind) {
        'text' => block['text'],
        'json' => block['value'] ?? block['data'],
        'file' ||
        'image' ||
        'audio' => block['name'] ?? block['uri'] ?? block['path'],
        _ => block['value'] ?? block['data'] ?? block['text'],
      };
      if (value == null) continue;
      values.add(value is String ? value : jsonEncode(value));
    }
    return values.join('\n');
  }

  Future<void> _hydrateInteraction(Conversation conversation) async {
    try {
      final snapshot = await _api.getRun(conversation.runId);
      _applySnapshot(conversation, snapshot);
      notifyListeners();
      _persist();
    } on Object catch (exception) {
      error = exception.toString();
      notifyListeners();
    }
  }

  void _applySnapshot(
    Conversation conversation,
    Map<String, Object?> snapshot,
  ) {
    final rawRun = snapshot['run'];
    RunStatus? nextStatus;
    DateTime? completedAt;
    if (rawRun is Map) {
      nextStatus = runStatusFromWire(rawRun['state']?.toString());
      completedAt = DateTime.tryParse(rawRun['updated_at']?.toString() ?? '');
      conversation.sessionId = rawRun['session_id']?.toString();
      conversation.turnId =
          rawRun['active_turn_id']?.toString() ?? conversation.turnId;
    }
    final interaction = snapshot['interaction'];
    conversation.pendingInteraction =
        interaction is Map && interaction['status']?.toString() == 'pending'
        ? PendingInteraction.fromJson(interaction.cast<String, Object?>())
        : null;
    if (nextStatus != null) {
      if (_isTerminal(nextStatus)) {
        _applyTerminalState(
          conversation,
          nextStatus,
          promoteFinal: nextStatus == RunStatus.completed,
          completedAt: completedAt,
        );
      } else {
        conversation.status = nextStatus;
        if (nextStatus == RunStatus.suspended) {
          _pauseProcessPanel(conversation, pausedAt: completedAt);
        } else if (nextStatus == RunStatus.running) {
          _resumeProcessPanel(conversation, resumedAt: completedAt);
        }
      }
    }
  }

  void _applyTerminalState(
    Conversation conversation,
    RunStatus status, {
    bool promoteFinal = false,
    DateTime? completedAt,
    String failureMessage = '',
  }) {
    conversation.status = status;
    conversation.thinking = false;
    conversation.pendingInteraction = null;
    _finishStreamingMessages(conversation);
    _finishProcessPanel(
      conversation,
      promoteFinal: promoteFinal,
      completedAt: completedAt,
      failed: status == RunStatus.failed,
      failureMessage: failureMessage,
    );
    conversation.resetCompletedGoalMode();
    if (status == RunStatus.completed &&
        conversation.pendingPlanExecution != null) {
      scheduleMicrotask(() => _startApprovedPlan(conversation));
    } else if (status == RunStatus.failed || status == RunStatus.cancelled) {
      conversation.pendingPlanExecution = null;
    }
  }

  Future<void> _startApprovedPlan(Conversation conversation) async {
    final pending = conversation.pendingPlanExecution;
    if (_disposed ||
        pending == null ||
        conversationAgentDeleted(conversation) ||
        conversation.status != RunStatus.completed ||
        conversation.runId != pending['plan_run_id'] ||
        !_startingApprovedPlans.add(conversation.id)) {
      return;
    }
    try {
      final body = (pending['request'] as Map).cast<String, Object?>();
      final message = (body['messages'] as List).first as Map;
      final prompt = message['text'].toString();
      final messageId = 'plan-execution:${pending['plan_run_id']}';
      if (!conversation.messages.any((item) => item.id == messageId)) {
        conversation.messages.add(
          ChatMessage(
            id: messageId,
            role: 'user',
            text: prompt,
            content: [ChatMessageContent.text(prompt)],
            preferredSkills:
                (body['preferred_skills'] as List? ?? []).whereType<String>().toList(),
          ),
        );
        conversation.processPanels.add(
          RuntimeProcessPanel(
            id: messageId,
            anchorMessageId: messageId,
            startedAt: DateTime.now(),
          ),
        );
      }
      conversation.invocationMode = InvocationMode.goal;
      conversation.status = RunStatus.starting;
      conversation.pendingInteraction = null;
      notifyListeners();
      await _saveConversations();
      if (_disposed) return;
      _listen(conversation, _api.startRun(body));
    } finally {
      _startingApprovedPlans.remove(conversation.id);
    }
  }

  int _snapshotRunSequence(Map<String, Object?> snapshot) {
    final rawRun = snapshot['run'];
    if (rawRun is! Map) return 0;
    return (rawRun['last_run_sequence'] as num?)?.toInt() ?? 0;
  }

  void clearError() {
    error = null;
    notifyListeners();
  }

  Future<void> _hydrateSessionTree(Conversation root) async {
    final sessionId = root.sessionId;
    if (sessionId == null ||
        sessionId.isEmpty ||
        !_hydratingSessionTrees.add(sessionId)) {
      return;
    }
    try {
      final nodes = await _api.getSessionTree(sessionId);
      if (_disposed || root.archived || root.sessionId != sessionId) return;
      for (final node in nodes) {
        _upsertSubSession(root, node);
      }
      if (_treeHasActiveRun(root)) _subscribeSessionTree(root);
      if (nodes.isNotEmpty) {
        notifyListeners();
        _persist();
      }
    } on Object {
      // A stale local conversation can be reopened and retried.
    } finally {
      _hydratingSessionTrees.remove(sessionId);
    }
  }

  void _subscribeSessionTree(Conversation root) {
    final sessionId = root.sessionId;
    if (sessionId == null ||
        sessionId.isEmpty ||
        !_treeHasActiveRun(root) ||
        _treeStreams.containsKey(root.id)) {
      return;
    }
    _treeReconnectTimers.remove(root.id)?.cancel();
    late final StreamSubscription<Map<String, Object?>> subscription;
    subscription = _api
        .subscribeSessionTree(sessionId)
        .listen(
          (value) => _applySessionTreeEnvelope(root, value),
          onError: (Object _, StackTrace _) {
            if (identical(_treeStreams[root.id], subscription)) {
              _treeStreams.remove(root.id);
            }
            _scheduleSessionTreeReconnect(root);
          },
          onDone: () {
            if (identical(_treeStreams[root.id], subscription)) {
              _treeStreams.remove(root.id);
            }
            // A normal HTTP stream close is still premature while the root or
            // one of its children is active. Reconnect just as we do for an
            // error so a transient/proxy close cannot hide later child
            // Sessions and their message events from the conversation flow.
            _scheduleSessionTreeReconnect(root);
          },
          cancelOnError: true,
        );
    _treeStreams[root.id] = subscription;
  }

  void _scheduleSessionTreeReconnect(Conversation root) {
    if (_disposed || !_treeHasActiveRun(root)) return;
    _treeReconnectTimers.putIfAbsent(
      root.id,
      () => Timer(const Duration(seconds: 1), () {
        _treeReconnectTimers.remove(root.id);
        if (!_disposed && _treeHasActiveRun(root)) {
          _subscribeSessionTree(root);
        }
      }),
    );
  }

  void _applySessionTreeEnvelope(
    Conversation root,
    Map<String, Object?> envelope,
  ) {
    final kind = envelope['kind']?.toString();
    if (kind == 'session.discovered') {
      final previousCount = root.subSessions.length;
      if (_upsertSubSession(root, envelope) != null ||
          root.subSessions.length != previousCount) {
        notifyListeners();
        _persistRuntimeActivity();
      }
    } else if (kind == 'session.event') {
      final sessionId = envelope['session_id']?.toString() ?? '';
      final child = root.subSessions
          .where((value) => value.sessionId == sessionId)
          .firstOrNull;
      final rawEvent = envelope['event'];
      if (child != null && child.backgroundTaskState == null && rawEvent is Map) {
        _applyEvent(child, rawEvent.cast<String, Object?>());
      }
    }
  }

  Conversation? _upsertSubSession(
    Conversation root,
    Map<String, Object?> node,
  ) {
    final rawSession = node['session'];
    final rawRun = node['run'];
    if (rawSession is! Map || rawRun is! Map) return null;
    final session = rawSession.cast<String, Object?>();
    final run = rawRun.cast<String, Object?>();
    final sessionId = session['session_id']?.toString() ?? '';
    if (sessionId.isEmpty) return null;
    final background = node['invocation_mode'] == 'background_delegation';
    var child = root.subSessions
        .where((value) => value.sessionId == sessionId)
        .firstOrNull;
    final taskName = node['task_name']?.toString().trim() ?? '';
    final task = node['task']?.toString().trim() ?? '';
    final originalTask = node['original_task']?.toString().trim() ?? '';
    final prompt = task.isNotEmpty ? task : originalTask;
    final runId = run['run_id']?.toString() ?? '';
    final state = run['state']?.toString() ?? 'queued';
    final nextStatus = background ? _backgroundRunStatus(state) : runStatusFromWire(state);
    final parentToolCallId =
        node['parent_tool_call_id']?.toString().trim() ?? '';
    if (child == null) {
      child = Conversation(
        id: 'sub-session:$sessionId',
        title: taskName.isEmpty ? '子任务' : taskName,
        agentId: node['agent_id']?.toString() ?? '',
        sessionId: sessionId,
        parentSessionId: session['parent_session_id']?.toString(),
        parentRunId: node['parent_run_id']?.toString(),
        parentToolCallId: parentToolCallId.isEmpty ? null : parentToolCallId,
        runId: runId,
        status: nextStatus,
        createdAt: DateTime.tryParse(session['created_at']?.toString() ?? ''),
      );
      root.subSessions.add(child);
      root.subSessions.sort(
        (left, right) => left.createdAt.compareTo(right.createdAt),
      );
    } else {
      if (taskName.isNotEmpty) child.title = taskName;
      child.agentId = node['agent_id']?.toString() ?? child.agentId;
      child.parentSessionId =
          session['parent_session_id']?.toString() ?? child.parentSessionId;
      child.parentRunId =
          node['parent_run_id']?.toString() ?? child.parentRunId;
      if (parentToolCallId.isNotEmpty) {
        child.parentToolCallId = parentToolCallId;
      }
      if (runId.isNotEmpty && runId != child.runId) {
        child.runId = runId;
        child.runSequence = 0;
        child.previewSequence = 0;
        child.previewEpoch = null;
      }
    }
    if (background) {
      if (child.backgroundTaskState == null) {
        // Retire any full worker copy cached by older Desktop versions.
        child.messages.clear();
        child.processPanels.clear();
        child.runtimeEvents.clear();
        child.pendingInteraction = null;
        child.runSequence = 0;
        child.previewEpoch = null;
        child.previewSequence = 0;
      }
      child.backgroundTaskState = switch (state) {
        'suspended' => 'waiting_for_user',
        'resuming' || 'suspend_requested' => 'running',
        _ => state,
      };
      child.status = nextStatus;
      return child;
    }
    _syncSubSessionRunPresentation(
      child,
      run,
      prompt: prompt,
      status: nextStatus,
    );
    if (_isTerminal(nextStatus)) {
      _applyTerminalState(
        child,
        nextStatus,
        promoteFinal: nextStatus == RunStatus.completed,
        completedAt: DateTime.tryParse(run['updated_at']?.toString() ?? ''),
      );
    } else {
      child.status = nextStatus;
    }
    return child;
  }

  RunStatus _backgroundRunStatus(String state) => runStatusFromWire(
    state == 'waiting_for_user' ? 'suspended' : state,
  );

  void _syncSubSessionRunPresentation(
    Conversation child,
    Map<String, Object?> run, {
    required String prompt,
    required RunStatus status,
  }) {
    final runId = run['run_id']?.toString() ?? child.runId;
    if (runId.isEmpty) return;
    final promptId = 'sub-task:${child.sessionId}:$runId';
    final startedAt =
        DateTime.tryParse(run['created_at']?.toString() ?? '') ??
        child.createdAt;
    if (prompt.isNotEmpty) {
      final legacyPromptId = 'sub-task:${child.sessionId}';
      final runPanelAnchors = {
        for (final panel in child.processPanels)
          if (panel.runId == runId) panel.anchorMessageId,
      };
      final candidateIndexes = <int>[];
      for (var index = 0; index < child.messages.length; index++) {
        final message = child.messages[index];
        if (message.role != 'user') continue;
        if (message.id == promptId ||
            (message.id == legacyPromptId &&
                (message.text.trim() == prompt ||
                    runPanelAnchors.contains(message.id))) ||
            (message.text.trim() == prompt &&
                runPanelAnchors.contains(message.id))) {
          candidateIndexes.add(index);
        }
      }

      if (candidateIndexes.isEmpty) {
        child.messages.add(
          ChatMessage(
            id: promptId,
            role: 'user',
            text: prompt,
            createdAt: startedAt,
          ),
        );
      } else {
        final preferredIndex = candidateIndexes.firstWhere(
          (index) => runPanelAnchors.contains(child.messages[index].id),
          orElse: () => candidateIndexes.first,
        );
        final preferred = child.messages[preferredIndex];
        final candidateIds = {
          for (final index in candidateIndexes) child.messages[index].id,
        };
        child.messages[preferredIndex] = ChatMessage(
          id: promptId,
          role: 'user',
          text: prompt,
          streaming: preferred.streaming,
          processOnly: preferred.processOnly,
          sequence: preferred.sequence,
          createdAt: startedAt,
        );
        for (final index in candidateIndexes.reversed) {
          if (index != preferredIndex) child.messages.removeAt(index);
        }
        for (var index = 0; index < child.processPanels.length; index++) {
          final panel = child.processPanels[index];
          if (panel.runId != runId &&
              !candidateIds.contains(panel.anchorMessageId)) {
            continue;
          }
          if (panel.anchorMessageId == promptId) continue;
          child.processPanels[index] = RuntimeProcessPanel(
            id: panel.id,
            anchorMessageId: promptId,
            runId: panel.runId,
            startedAt: panel.startedAt,
            completedAt: panel.completedAt,
            running: panel.running,
            failed: panel.failed,
            failureMessage: panel.failureMessage,
            activities: panel.activities,
          );
        }
      }
    }
    final completedAt = DateTime.tryParse(run['updated_at']?.toString() ?? '');
    final terminal = _isTerminal(status);
    var panel = child.processPanels
        .where((value) => value.runId == runId)
        .firstOrNull;
    if (panel == null) {
      panel = RuntimeProcessPanel(
        id: 'sub-process:$runId',
        anchorMessageId: promptId,
        runId: runId,
        startedAt: startedAt,
        completedAt: terminal ? completedAt : null,
        running: !terminal,
      );
      child.processPanels.add(panel);
    } else {
      panel.startedAt = startedAt;
      panel.running = !terminal;
      panel.completedAt = terminal ? completedAt : null;
    }
  }

  void _restoreConversations() {
    final raw = _preferences?.getString(_conversationsKey);
    if (raw == null || raw.isEmpty) return;
    var migratedArchived = false;
    try {
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return;
      for (final entry in decoded.entries) {
        final values = entry.value;
        if (values is! List) continue;
        final groupId = entry.key.toString();
        for (final value in values) {
          if (value is! Map) continue;
          final conversation = Conversation.fromJson(
            value.cast<String, Object?>(),
          );
          if (conversation.archived) {
            migratedArchived = true;
            _loadArchivedConversations(notify: false);
            _archivedConversationCache
                .putIfAbsent(groupId, () => [])
                .add(conversation);
          } else {
            _conversations.putIfAbsent(groupId, () => []).add(conversation);
          }
        }
      }
      if (migratedArchived) _persist();
    } on FormatException {
      // A corrupt UI cache must not prevent the runtime from starting.
    }
  }

  Future<void> _saveConversations() async {
    await _saveStudios();
    await _preferences?.setString(
      _conversationsKey,
      jsonEncode({
        for (final entry in _conversations.entries)
          if (!entry.key.startsWith('studio_'))
            entry.key: [for (final value in entry.value) value.toJson()],
      }),
    );
  }

  void _persistRuntimeActivity() {
    if (_preferences == null) return;
    _runtimeActivitySavePending = true;
    if (_disposed || _runtimeActivitySaveTimer != null) return;
    // Startup replays events in bursts. Serialize the latest state once per
    // interval, with at most one pending write for subsequent events.
    _runtimeActivitySaveTimer = Timer(const Duration(milliseconds: 500), () async {
      _runtimeActivitySavePending = false;
      try {
        await _saveConversations();
      } on Object catch (exception) {
        debugPrint('Could not save Sage conversation activity: $exception');
      } finally {
        _runtimeActivitySaveTimer = null;
        if (_runtimeActivitySavePending) {
          if (_disposed) {
            unawaited(_saveConversations());
          } else {
            _persistRuntimeActivity();
          }
        }
      }
    });
  }

  void _persist() {
    final preferences = _preferences;
    if (preferences == null) return;
    unawaited(_saveConversations());
    if (archivedConversationsLoaded) {
      unawaited(
        preferences.setString(
          archivedConversationsKey,
          jsonEncode({
            for (final entry in _archivedConversationCache.entries)
              entry.key: [for (final value in entry.value) value.toJson()],
          }),
        ),
      );
    }
  }

  String _id(String prefix) =>
      '${prefix}_${DateTime.now().microsecondsSinceEpoch}_${_nextId++}';

  String _newSessionId() {
    final timestamp = DateTime.now().millisecondsSinceEpoch;
    final random = _sessionIdRandom.nextInt(1000000).toString().padLeft(6, '0');
    return 'session_${timestamp}_$random';
  }

  int _nextId = 0;

  @override
  void dispose() {
    _disposed = true;
    if (_runtimeActivitySaveTimer?.isActive == true) {
      _runtimeActivitySaveTimer?.cancel();
      if (_runtimeActivitySavePending) unawaited(_saveConversations());
    }
    desktopPlugins.dispose();
    _workspaceRefreshTimer?.cancel();
    _agentStatusTimer?.cancel();
    _studioPollTimer?.cancel();
    _streamingTextRevealTimer?.cancel();
    _pendingTextReveals.clear();
    for (final subscription in _streams.values) {
      unawaited(subscription.cancel());
    }
    _streams.clear();
    for (final subscription in _treeStreams.values) {
      unawaited(subscription.cancel());
    }
    _treeStreams.clear();
    for (final timer in _treeReconnectTimers.values) {
      timer.cancel();
    }
    _treeReconnectTimers.clear();
    _runtimeHost?.detach();
    super.dispose();
  }
}
