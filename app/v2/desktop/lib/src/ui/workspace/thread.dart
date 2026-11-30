part of '../workspace_screen.dart';

class _ThreadPanel extends StatefulWidget {
  const _ThreadPanel({
    super.key,
    required this.onReplayFrame,
    required this.controller,
    required this.railCollapsed,
    required this.workspaceCollapsed,
    required this.onToggleRail,
    required this.onToggleWorkspace,
    required this.onOpenPlan,
    required this.onOpenBackgroundTask,
    this.compact = false,
  });

  final WorkspaceController controller;
  final bool railCollapsed;
  final bool workspaceCollapsed;
  final VoidCallback onToggleRail;
  final VoidCallback onToggleWorkspace;
  final bool compact;
  final ValueChanged<String> onOpenPlan;
  final ValueChanged<BackgroundTask> onOpenBackgroundTask;

  final ValueChanged<ReplayHtmlFrame?> onReplayFrame;

  @override
  State<_ThreadPanel> createState() => _ThreadPanelState();
}

class _ThreadPanelState extends State<_ThreadPanel> {
  bool _replaying = false;
  Timer? _taskTimer;
  bool _loadingTasks = false;
  bool _taskRefreshPending = false;
  RuntimeActivity? _lastSubmission;
  List<BackgroundTask> _backgroundTasks = const [];
  BackgroundTask? _inspectedTask;
  bool _workerLoadFailed = false;

  @override
  void initState() {
    super.initState();
    unawaited(_refreshTasks());
    _taskTimer = Timer.periodic(
      const Duration(seconds: 4),
      (_) => unawaited(_refreshTasks()),
    );
  }

  @override
  void didUpdateWidget(covariant _ThreadPanel oldWidget) {
    super.didUpdateWidget(oldWidget);
    final conversation = widget.controller.selectedConversation;
    if (conversation == null || conversation.runId.isEmpty) return;
    final submission = conversation.processPanels.reversed
        .takeWhile((panel) => panel.runId == conversation.runId)
        .expand((panel) => panel.activities.reversed)
        .where(
          (activity) =>
              activity.label == 'sys_submit_background_tasks' &&
              !activity.active &&
              !activity.failed &&
              activity.result.isNotEmpty,
        )
        .firstOrNull;
    if (submission == null || identical(submission, _lastSubmission)) return;
    _lastSubmission = submission;
    unawaited(_refreshTasks());
  }

  @override
  void dispose() {
    _taskTimer?.cancel();
    super.dispose();
  }

  Future<void> _refreshTasks() async {
    if (!mounted) return;
    final worker = widget.controller.selectedDisplayConversation;
    if (worker != null && worker.backgroundTaskState != null) {
      if (!_loadingTasks) await _refreshWorker(worker);
      return;
    }
    final conversation = widget.controller.selectedConversation;
    final sessionId = conversation?.sessionId;
    if (sessionId == null ||
        conversation == null ||
        widget.controller.viewingSubSession) {
      return;
    }
    if (_loadingTasks) {
      _taskRefreshPending = true;
      return;
    }
    _loadingTasks = true;
    try {
      final page = await widget.controller.backgroundTasks(
        sessionId: sessionId,
      );
      if (!mounted || widget.controller.selectedConversation != conversation)
        return;
      final current = _backgroundTasks;
      final next = page.items;
      if (next.length != current.length ||
          next.indexed.any((entry) {
            final previous = current[entry.$1];
            final task = entry.$2;
            return previous.id != task.id ||
                previous.cursor != task.cursor ||
                previous.deliveryRunId != task.deliveryRunId ||
                previous.deliveryMessages.lastOrNull?.id !=
                    task.deliveryMessages.lastOrNull?.id;
          })) {
        setState(() => _backgroundTasks = next);
      }
      widget.controller.observeBackgroundDeliveries(conversation, next);
    } on Object {
      // The conversation remains usable while the sidecar reconnects.
    } finally {
      _loadingTasks = false;
      if (mounted && _taskRefreshPending) {
        _taskRefreshPending = false;
        unawaited(_refreshTasks());
      }
    }
  }

  Future<void> _refreshWorker(Conversation worker) async {
    _loadingTasks = true;
    try {
      final task = await widget.controller.backgroundTask(worker.runId);
      if (!mounted || !identical(widget.controller.selectedDisplayConversation, worker)) return;
      setState(() {
        _inspectedTask = task;
        _workerLoadFailed = false;
      });
      await widget.controller.loadBackgroundSessionEvents(worker, task);
    } on Object {
      if (mounted) setState(() => _workerLoadFailed = true);
    } finally {
      _loadingTasks = false;
    }
  }

  @override
  Widget build(BuildContext context) {
    final controller = widget.controller;
    final conversation = controller.selectedDisplayConversation;
    if (conversation == null) return const SizedBox.shrink();
    final readOnly = controller.viewingSubSession;
    final activeTasks = readOnly
        ? const <BackgroundTask>[]
        : _backgroundTasks
              .where((task) => task.active)
              .toList();
    final inspectedTask = _inspectedTask;
    final backgroundWorker = conversation.backgroundTaskState != null;
    final interaction = conversation.pendingInteraction;
    final interactionCard =
        backgroundWorker && inspectedTask != null && inspectedTask.interaction != null
        ? _BackgroundTaskInteraction(
            key: ValueKey(inspectedTask.interaction!.id),
            task: inspectedTask,
            interaction: inspectedTask.interaction!,
            controller: controller,
            onChanged: _refreshTasks,
          )
        : !backgroundWorker && interaction != null && !_isInlineQuestionnaire(interaction)
        ? _InteractionCard(
            key: ValueKey(interaction.id),
            interaction: interaction,
            onOpenPlan: widget.onOpenPlan,
            onReply: readOnly
                ? controller.replyDisplayInteraction
                : controller.replyInteraction,
          )
        : null;
    return DecoratedBox(
      decoration: BoxDecoration(color: Theme.of(context).colorScheme.surface),
      child: Column(
        children: [
          _ThreadHeader(
            controller: controller,
            conversation: conversation,
            onReplay: _replaying
                ? null
                : () => setState(() => _replaying = true),
            railCollapsed: widget.railCollapsed,
            compact: widget.compact,
            workspaceCollapsed: widget.workspaceCollapsed,
            onToggleRail: widget.onToggleRail,
            onToggleWorkspace: widget.onToggleWorkspace,
            onOpenTask: inspectedTask == null
                ? null
                : () => widget.onOpenBackgroundTask(inspectedTask),
          ),
          if (_workerLoadFailed)
            _TaskButton(
              label: context.l10n.text('tasks.retry'),
              onTap: _refreshTasks,
              compact: true,
            ),
          if (_replaying)
            Expanded(
              child: _ConversationReplay(
                source: conversation,
                controller: controller,
                onFrame: widget.onReplayFrame,
                onClose: () {
                  widget.onReplayFrame(null);
                  setState(() => _replaying = false);
                },
              ),
            )
          else if (backgroundWorker && conversation.messages.isEmpty)
            Expanded(
              child: _workerLoadFailed
                  ? const SizedBox.shrink()
                  : const Center(child: CircularProgressIndicator()),
            )
          else if (conversation.messages.isEmpty &&
              conversation.pendingInteraction == null)
            Expanded(
              child: Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 900),
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 24),
                    // Keep the input controls visible when localized text or
                    // the mode toolbar needs additional lines.
                    child: SingleChildScrollView(
                      reverse: true,
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Text(
                            context.l10n.text('workspace.emptyPrompt'),
                            style: Theme.of(context).textTheme.headlineMedium
                                ?.copyWith(
                                  fontSize: 30,
                                  fontWeight: FontWeight.w500,
                                  letterSpacing: -0.6,
                                ),
                          ),
                          const SizedBox(height: 42),
                          if (!readOnly)
                            _Composer(
                              controller: controller,
                              conversation: conversation,
                            ),
                        ],
                      ),
                    ),
                  ),
                ),
              ),
            )
          else ...[
            Expanded(
              child: _MessageList(
                controller: controller,
                conversation: conversation,
                readOnly: backgroundWorker,
                backgroundTasks: readOnly
                    ? const []
                    : _backgroundTasks.where((task) => !task.active).toList(),
                onOpenBackgroundTask: widget.onOpenBackgroundTask,
                subSessions:
                    controller.selectedConversation?.subSessions ?? const [],
              ),
            ),
            ?interactionCard,
            if (!backgroundWorker && _isPlanApproval(conversation.pendingInteraction))
              Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 680),
                  child: Padding(
                    padding: EdgeInsets.fromLTRB(
                      20,
                      2,
                      20,
                      widget.compact ? 18 : 24,
                    ),
                    child: _PlanDecisionComposer(
                      key: ValueKey(
                        'plan-decision:${conversation.pendingInteraction!.id}',
                      ),
                      interaction: conversation.pendingInteraction!,
                      initialFeedback: controller.planFeedbackDraft(
                        conversation.pendingInteraction!.id,
                      ),
                      onFeedbackChanged: (text) =>
                          controller.setPlanFeedbackDraft(
                            conversation.pendingInteraction!.id,
                            text,
                          ),
                      onReply: readOnly
                          ? controller.replyDisplayInteraction
                          : controller.replyInteraction,
                    ),
                  ),
                ),
              ),
            if (activeTasks.isNotEmpty)
              Center(
                child: ConstrainedBox(
                  constraints: BoxConstraints(
                    maxWidth: 820,
                    maxHeight: min(
                      224.0,
                      MediaQuery.sizeOf(context).height * (widget.compact ? .16 : .28),
                    ),
                  ),
                  child: SingleChildScrollView(
                    key: const ValueKey('background-approval-shelf'),
                    primary: false,
                    padding: const EdgeInsets.symmetric(horizontal: 34),
                    child: Column(
                      children: [
                        for (final task in activeTasks)
                          Padding(
                            padding: const EdgeInsets.only(bottom: 6),
                            child: task.interaction?.type == 'approval'
                                ? _BackgroundTaskInteraction(
                                    key: ValueKey('background-approval:${task.id}:${task.interaction!.id}'),
                                    task: task,
                                    interaction: task.interaction!,
                                    controller: controller,
                                    onChanged: _refreshTasks,
                                    inline: true,
                                    onOpenTask: () => widget.onOpenBackgroundTask(task),
                                  )
                                : _BackgroundTaskCard(
                                    task: task,
                                    onOpen: () => widget.onOpenBackgroundTask(task),
                                    showActivity: true,
                                  ),
                          ),
                      ],
                    ),
                  ),
                ),
              ),
            if (!readOnly)
              Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 820),
                  child: Padding(
                    padding: EdgeInsets.fromLTRB(
                      34,
                      8,
                      34,
                      widget.compact ? 18 : 24,
                    ),
                    child: _Composer(
                      controller: controller,
                      conversation: conversation,
                    ),
                  ),
                ),
              ),
          ],
        ],
      ),
    );
  }
}

class _ThreadHeader extends StatelessWidget {
  const _ThreadHeader({
    required this.controller,
    required this.onReplay,
    required this.conversation,
    required this.railCollapsed,
    required this.compact,
    required this.workspaceCollapsed,
    required this.onToggleRail,
    required this.onToggleWorkspace,
    this.onOpenTask,
  });

  final WorkspaceController controller;
  final VoidCallback? onReplay;
  final Conversation conversation;
  final bool railCollapsed;
  final bool compact;
  final bool workspaceCollapsed;
  final VoidCallback onToggleRail;
  final VoidCallback onToggleWorkspace;
  final VoidCallback? onOpenTask;

  @override
  Widget build(BuildContext context) {
    return _PaneHeader(
      railCollapsed: railCollapsed,
      children: [
        if (railCollapsed || compact) ...[
          _HeaderIconButton(
            keyValue: railCollapsed
                ? 'rail-expand-button'
                : 'rail-collapse-button',
            icon: CupertinoIcons.sidebar_left,
            tooltip: context.l10n.text(
              railCollapsed
                  ? 'workspace.expandSidebar'
                  : 'workspace.collapseSidebar',
            ),
            semanticsLabel: context.l10n.text(
              railCollapsed
                  ? 'workspace.expandSidebar'
                  : 'workspace.collapseSidebar',
            ),
            highlighted: railCollapsed,
            onTap: onToggleRail,
          ),
          const SizedBox(width: 14),
        ],
        Expanded(
          child: Text(
            context.l10n.conversationTitle(conversation.title),
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: Theme.of(context).textTheme.titleMedium?.copyWith(
              fontSize: 15,
              fontWeight: FontWeight.w700,
            ),
          ),
        ),
        if (conversation.backgroundTaskState case final state?) ...[
          Text(context.l10n.text('tasks.$state')),
          if (onOpenTask != null)
            _HeaderIconButton(
              icon: CupertinoIcons.ellipsis,
              tooltip: context.l10n.text('tasks.title'),
              onTap: onOpenTask!,
            ),
        ] else if (conversation.status != RunStatus.idle) ...[
          _RunStatusChip(status: conversation.status),
          const SizedBox(width: 4),
        ],
        if (conversation.backgroundTaskState == null && {
          RunStatus.starting,
          RunStatus.running,
        }.contains(conversation.status))
          _HeaderIconButton(
            icon: CupertinoIcons.pause,
            onTap: controller.pause,
          ),
        if (conversation.backgroundTaskState == null &&
            conversation.status == RunStatus.suspended &&
            conversation.pendingInteraction == null)
          _HeaderIconButton(
            icon: CupertinoIcons.play,
            onTap: controller.resume,
          ),
        if (conversation.backgroundTaskState == null && {
          RunStatus.starting,
          RunStatus.running,
          RunStatus.suspending,
          RunStatus.suspended,
        }.contains(conversation.status))
          _HeaderIconButton(
            icon: CupertinoIcons.stop_fill,
            onTap: controller.cancel,
          ),
        if (onReplay != null &&
            (conversation.messages.any(
                  (message) => message.role == 'assistant',
                ) ||
                conversation.processPanels.any((panel) => !panel.running)))
          _HeaderIconButton(
            keyValue: 'conversation-replay-button',
            icon: CupertinoIcons.play_rectangle,
            tooltip: context.l10n.text('workspace.replay'),
            onTap: onReplay!,
          ),
        const SizedBox(width: 8),
        _HeaderIconButton(
          keyValue: workspaceCollapsed
              ? 'canvas-expand-button'
              : 'canvas-collapse-button',
          icon: CupertinoIcons.sidebar_right,
          onTap: onToggleWorkspace,
        ),
      ],
    );
  }
}

class _MessageList extends StatefulWidget {
  const _MessageList({
    super.key,
    required this.controller,
    required this.conversation,
    this.subSessions = const [],
    this.backgroundTasks = const [],
    this.onOpenBackgroundTask,
    this.readOnly = false,
    this.replayNow,
  });

  final WorkspaceController controller;
  final Conversation conversation;
  final List<Conversation> subSessions;
  final List<BackgroundTask> backgroundTasks;
  final ValueChanged<BackgroundTask>? onOpenBackgroundTask;
  final bool readOnly;
  final DateTime Function()? replayNow;

  @override
  State<_MessageList> createState() => _MessageListState();
}

class _MessageListState extends State<_MessageList> {
  final _scrollController = ScrollController();
  final _scrollViewportKey = GlobalKey();
  final Map<int, GlobalKey> _messageKeys = {};
  bool _showScrollToBottom = false;
  bool _jumpFocusUpdateScheduled = false;
  bool _jumpInProgress = false;
  int _jumpRequestId = 0;
  int? _activeJumpMessageIndex;
  String _contentSignature = '';

  Conversation get conversation => widget.conversation;

  @override
  void initState() {
    super.initState();
    _contentSignature = _signature();
    _scrollController.addListener(_handleScroll);
    WidgetsBinding.instance.addPostFrameCallback((_) => _jumpToBottom());
  }

  @override
  void didUpdateWidget(covariant _MessageList oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.conversation.id != widget.conversation.id) {
      _jumpRequestId++;
      _jumpInProgress = false;
      _activeJumpMessageIndex = null;
      _messageKeys.clear();
      WidgetsBinding.instance.addPostFrameCallback((_) => _jumpToBottom());
    }
    final nextSignature = _signature();
    if (nextSignature == _contentSignature) return;
    final shouldFollow =
        !_scrollController.hasClients ||
        _scrollController.position.maxScrollExtent -
                _scrollController.position.pixels <
            96;
    _contentSignature = nextSignature;
    if (shouldFollow) {
      WidgetsBinding.instance.addPostFrameCallback((_) => _scrollToBottom());
    }
  }

  @override
  void dispose() {
    _scrollController
      ..removeListener(_handleScroll)
      ..dispose();
    super.dispose();
  }

  String _signature() {
    final messageSignature = conversation.messages
        .map(
          (message) =>
              '${message.id}:${message.renderedText.length}:${message.streaming}:${message.processOnly}',
        )
        .join('|');
    final processSignature = conversation.processPanels
        .map(
          (panel) =>
              '${panel.id}:${panel.running}:${panel.activities.length}:'
              '${panel.activities.where((value) => value.active).length}:'
              '${panel.activities.fold<int>(0, (sum, value) => sum + value.result.length)}',
        )
        .join('|');
    final subSessionSignature = widget.subSessions
        .map(
          (value) =>
              '${value.sessionId}:${value.status}:${value.runSequence}:'
              '${value.messages.fold<int>(0, (sum, message) => sum + message.text.length)}:'
              '${value.pendingInteraction?.id ?? ''}',
        )
        .join('|');
    final taskSignature = widget.backgroundTasks
        .map((task) => '${task.id}:${task.cursor}')
        .join('|');
    final interaction = conversation.pendingInteraction;
    final interactionSignature = interaction == null
        ? ''
        : '${interaction.id}:${interaction.type}:${interaction.payload.hashCode}';
    return '$messageSignature:$processSignature:$subSessionSignature:'
        '${conversation.thinking}:$interactionSignature:$taskSignature';
  }

  void _handleScroll() {
    if (!_scrollController.hasClients) return;
    final next =
        _scrollController.position.maxScrollExtent -
            _scrollController.position.pixels >
        140;
    if (next != _showScrollToBottom && mounted) {
      setState(() => _showScrollToBottom = next);
    }
    _scheduleJumpFocusUpdate(_jumpTargets());
  }

  void _jumpToBottom() {
    if (!mounted || !_scrollController.hasClients) return;
    _scrollController.jumpTo(_scrollController.position.maxScrollExtent);
  }

  void _scrollToBottom() {
    if (!mounted || !_scrollController.hasClients) return;
    _scrollController.animateTo(
      _scrollController.position.maxScrollExtent,
      duration: const Duration(milliseconds: 220),
      curve: Curves.easeOutCubic,
    );
  }

  List<_ThreadJumpTarget> _jumpTargets() {
    final targets = <_ThreadJumpTarget>[];
    for (var index = 0; index < conversation.messages.length; index++) {
      final message = conversation.messages[index];
      if (message.processOnly) continue;
      final key = _messageKeys.putIfAbsent(index, GlobalKey.new);
      if (message.role != 'user') continue;
      targets.add(
        _ThreadJumpTarget(
          messageIndex: index,
          userLabel: _threadJumpLabel(message.text),
          summaryLabel: _threadJumpSummaryLabel(conversation.messages, index),
          key: key,
        ),
      );
    }
    _messageKeys.removeWhere(
      (index, _) =>
          index >= conversation.messages.length ||
          conversation.messages[index].processOnly,
    );
    return targets;
  }

  void _scheduleJumpFocusUpdate(List<_ThreadJumpTarget> targets) {
    if (_jumpFocusUpdateScheduled || _jumpInProgress || targets.isEmpty) {
      return;
    }
    _jumpFocusUpdateScheduled = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _jumpFocusUpdateScheduled = false;
      _updateJumpFocus(targets);
    });
  }

  void _updateJumpFocus(List<_ThreadJumpTarget> targets) {
    if (!mounted || _jumpInProgress || targets.isEmpty) return;
    final viewportRender = _scrollViewportKey.currentContext
        ?.findRenderObject();
    if (viewportRender is! RenderBox || !viewportRender.attached) return;
    final viewportTop = viewportRender.localToGlobal(Offset.zero).dy;
    final anchorY = viewportTop + 96;
    _ThreadJumpTarget? bestAbove;
    _ThreadJumpTarget? bestBelow;
    var bestAboveTop = -double.infinity;
    var bestBelowTop = double.infinity;

    for (final target in targets) {
      final renderObject = target.key.currentContext?.findRenderObject();
      if (renderObject is! RenderBox || !renderObject.attached) continue;
      final top = renderObject.localToGlobal(Offset.zero).dy;
      final bottom = top + renderObject.size.height;
      if (bottom < viewportTop) continue;
      if (top <= anchorY && top > bestAboveTop) {
        bestAbove = target;
        bestAboveTop = top;
      } else if (top < bestBelowTop) {
        bestBelow = target;
        bestBelowTop = top;
      }
    }

    final active = bestAbove ?? bestBelow;
    if (active == null || active.messageIndex == _activeJumpMessageIndex) {
      return;
    }
    setState(() => _activeJumpMessageIndex = active.messageIndex);
  }

  void _jumpToTarget(_ThreadJumpTarget target) {
    final requestId = ++_jumpRequestId;
    setState(() {
      _jumpInProgress = true;
      _activeJumpMessageIndex = target.messageIndex;
      _showScrollToBottom = false;
    });
    unawaited(
      _jumpToTargetAsync(target, requestId).whenComplete(() {
        if (!mounted || requestId != _jumpRequestId) return;
        setState(() => _jumpInProgress = false);
        _scheduleJumpFocusUpdate(_jumpTargets());
      }),
    );
  }

  Future<void> _jumpToTargetAsync(
    _ThreadJumpTarget target,
    int requestId,
  ) async {
    if (await _revealMountedTarget(target, requestId)) return;
    if (!_jumpRequestIsCurrent(requestId) || !_scrollController.hasClients) {
      return;
    }

    var position = _scrollController.position;
    var lowerBound = position.minScrollExtent;
    var upperBound = position.maxScrollExtent;
    final messageCount = max(1, conversation.messages.length);
    var probe = upperBound * (target.messageIndex / max(1, messageCount - 1));

    for (var attempt = 0; attempt < 8; attempt++) {
      if (!_jumpRequestIsCurrent(requestId) || !_scrollController.hasClients) {
        return;
      }
      position = _scrollController.position;
      upperBound = max(upperBound, position.maxScrollExtent);
      probe = probe.clamp(position.minScrollExtent, position.maxScrollExtent);
      if ((position.pixels - probe).abs() > 0.5) position.jumpTo(probe);
      await WidgetsBinding.instance.endOfFrame;
      if (await _revealMountedTarget(target, requestId)) return;

      final visibleRange = _visibleMessageRange();
      if (visibleRange != null) {
        if (target.messageIndex < visibleRange.first) {
          upperBound = min(upperBound, position.pixels);
        } else if (target.messageIndex > visibleRange.last) {
          lowerBound = max(lowerBound, position.pixels);
        } else {
          await WidgetsBinding.instance.endOfFrame;
          if (await _revealMountedTarget(target, requestId)) return;
        }
      }
      if (upperBound - lowerBound <= 1) break;
      probe = (lowerBound + upperBound) / 2;
    }

    if (!_jumpRequestIsCurrent(requestId) || !_scrollController.hasClients) {
      return;
    }
    position = _scrollController.position;
    position.jumpTo(
      probe.clamp(position.minScrollExtent, position.maxScrollExtent),
    );
    await WidgetsBinding.instance.endOfFrame;
    await _revealMountedTarget(target, requestId);
  }

  bool _jumpRequestIsCurrent(int requestId) {
    return mounted && requestId == _jumpRequestId;
  }

  ({int first, int last})? _visibleMessageRange() {
    final viewportRender = _scrollViewportKey.currentContext
        ?.findRenderObject();
    if (viewportRender is! RenderBox || !viewportRender.attached) return null;
    final viewportTop = viewportRender.localToGlobal(Offset.zero).dy;
    final viewportBottom = viewportTop + viewportRender.size.height;
    int? first;
    int? last;
    for (final entry in _messageKeys.entries) {
      final renderObject = entry.value.currentContext?.findRenderObject();
      if (renderObject is! RenderBox || !renderObject.attached) continue;
      final top = renderObject.localToGlobal(Offset.zero).dy;
      final bottom = top + renderObject.size.height;
      if (bottom < viewportTop || top > viewportBottom) continue;
      first = first == null ? entry.key : min(first, entry.key);
      last = last == null ? entry.key : max(last, entry.key);
    }
    if (first == null || last == null) return null;
    return (first: first, last: last);
  }

  Future<bool> _revealMountedTarget(
    _ThreadJumpTarget target,
    int requestId,
  ) async {
    if (!_jumpRequestIsCurrent(requestId) || !_scrollController.hasClients) {
      return false;
    }
    final targetRender = target.key.currentContext?.findRenderObject();
    if (targetRender is! RenderBox || !targetRender.attached) return false;
    final viewport = RenderAbstractViewport.maybeOf(targetRender);
    if (viewport == null) return false;
    final position = _scrollController.position;
    final revealOffset = viewport.getOffsetToReveal(targetRender, 0.08).offset;
    await position.animateTo(
      revealOffset.clamp(position.minScrollExtent, position.maxScrollExtent),
      duration: const Duration(milliseconds: 240),
      curve: Curves.easeOutCubic,
    );
    if (!_jumpRequestIsCurrent(requestId)) return false;
    await WidgetsBinding.instance.endOfFrame;
    return _correctTargetVisibility(target, requestId);
  }

  Future<bool> _correctTargetVisibility(
    _ThreadJumpTarget target,
    int requestId,
  ) async {
    if (!_jumpRequestIsCurrent(requestId) || !_scrollController.hasClients) {
      return false;
    }
    final targetRender = target.key.currentContext?.findRenderObject();
    final viewportRender = _scrollViewportKey.currentContext
        ?.findRenderObject();
    if (targetRender is! RenderBox ||
        viewportRender is! RenderBox ||
        !targetRender.attached ||
        !viewportRender.attached) {
      return false;
    }

    final targetTop = targetRender.localToGlobal(Offset.zero).dy;
    final targetProbeBottom = targetTop + min(targetRender.size.height, 72.0);
    final viewportTop = viewportRender.localToGlobal(Offset.zero).dy + 10;
    final viewportBottom = viewportTop + viewportRender.size.height - 20;
    var delta = 0.0;
    if (targetTop < viewportTop) {
      delta = targetTop - viewportTop;
    } else if (targetProbeBottom > viewportBottom) {
      delta = targetProbeBottom - viewportBottom;
    }
    if (delta.abs() < 1) return true;

    final position = _scrollController.position;
    final correctedOffset = (position.pixels + delta).clamp(
      position.minScrollExtent,
      position.maxScrollExtent,
    );
    if ((correctedOffset - position.pixels).abs() < 1) return true;
    await position.animateTo(
      correctedOffset,
      duration: const Duration(milliseconds: 160),
      curve: Curves.easeOutCubic,
    );
    return _jumpRequestIsCurrent(requestId);
  }

  @override
  Widget build(BuildContext context) {
    final children = <Widget>[];
    final shownTaskIds = <String>{};
    void addBackgroundTask(BackgroundTask task) {
      final open = widget.onOpenBackgroundTask;
      if (open == null || !shownTaskIds.add(task.id)) return;
      children.add(
        _BackgroundTaskCard(task: task, onOpen: () => open(task)),
      );
    }
    final attachedPanelIds = <String>{};
    final supersededUi = supersededOpenUiMessages(conversation.messages);
    final pendingInteraction = conversation.pendingInteraction;
    final pendingQuestionnaire =
        pendingInteraction != null && _isInlineQuestionnaire(pendingInteraction)
        ? pendingInteraction
        : null;
    final completedQuestionnaire = pendingQuestionnaire == null
        ? conversation.completedQuestionnaire ??
              _latestValidatedToolQuestionnaire(conversation)
        : null;
    final inlineQuestionnaire = pendingQuestionnaire ?? completedQuestionnaire;
    final questionnairePanelId =
        completedQuestionnaire?.payload['_process_panel_id']?.toString() ?? '';
    bool hiddenByQuestionnaire(ChatMessage message) =>
        questionnairePanelId.isNotEmpty &&
        message.role == 'assistant' &&
        _panelForMessage(message)?.id == questionnairePanelId;
    final visibleMessageIds = {
      for (final message in conversation.messages)
        if (!message.processOnly &&
            !hiddenByQuestionnaire(message) &&
            !supersededUi.contains(message.id))
          message.id,
    };
    final completionAnchors = {
      for (final task in widget.backgroundTasks)
        task.id: task.deliveryMessages.reversed
            .where((message) => visibleMessageIds.contains(message.id))
            .firstOrNull?.id,
    };
    Widget questionnaireCard() => IgnorePointer(
      ignoring:
          widget.readOnly ||
          (completedQuestionnaire != null &&
              conversation.status != RunStatus.completed),
      child: _InlineQuestionnaireCard(
        key: ValueKey('inline-questionnaire:${inlineQuestionnaire!.id}'),
        interaction: inlineQuestionnaire,
        onReply: completedQuestionnaire != null
            ? (decision, {text = '', payload = const {}}) async {
                if (decision != 'submit' ||
                    conversation.status != RunStatus.completed) {
                  return;
                }
                final rawAnswers = payload['answers'];
                final answers = rawAnswers is Map
                    ? rawAnswers.cast<String, Object?>()
                    : const <String, Object?>{};
                await widget.controller.sendQuestionnaire(
                  completedQuestionnaire,
                  _questionnaireResponseMessage(
                    completedQuestionnaire,
                    answers,
                    context.l10n.text('questionnaire.response'),
                  ),
                );
              }
            : widget.controller.viewingSubSession
            ? widget.controller.replyDisplayInteraction
            : widget.controller.replyInteraction,
      ),
    );
    var questionnaireInserted = false;
    var lastVisibleMessageIndex = -1;
    for (var index = conversation.messages.length - 1; index >= 0; index--) {
      if (!conversation.messages[index].processOnly &&
          !hiddenByQuestionnaire(conversation.messages[index]) &&
          !supersededUi.contains(conversation.messages[index].id)) {
        lastVisibleMessageIndex = index;
        break;
      }
    }
    for (
      var messageIndex = 0;
      messageIndex < conversation.messages.length;
      messageIndex++
    ) {
      final message = conversation.messages[messageIndex];
      if (message.processOnly ||
          hiddenByQuestionnaire(message) ||
          supersededUi.contains(message.id)) {
        continue;
      }
      for (final task in widget.backgroundTasks) {
        final completedAt = task.updatedAt;
        if (completionAnchors[task.id] == null &&
            completedAt != null && completedAt.isBefore(message.createdAt)) {
          addBackgroundTask(task);
        }
      }
      final panel = message.role == 'assistant'
          ? _panelForMessage(message)
          : null;
      children.add(
        KeyedSubtree(
          key: _messageKeys.putIfAbsent(messageIndex, GlobalKey.new),
          child: _MessageBubble(
            key: ValueKey(message.id),
            message: message,
            openUiController: widget.readOnly ? null : widget.controller,
            onEdit:
                !widget.readOnly &&
                    widget.controller.canRewriteLastUserMessage(
                      conversation,
                      message,
                    )
                ? (value) => widget.controller.rewriteLastUserMessage(
                    message.id,
                    value,
                  )
                : null,
            onBranch:
                !widget.readOnly &&
                    panel != null &&
                    panel.runId.isNotEmpty &&
                    !panel.running &&
                    panel.completedAt != null &&
                    !widget.controller.viewingSubSession
                ? () => widget.controller.branchFromRun(panel.runId)
                : null,
            onReference: (value) => widget.controller.referenceMessage(
              message,
              value,
              label: context.l10n.text('workspace.reference'),
            ),
            onLoadReference: widget.controller.loadMessageReference,
          ),
        ),
      );
      for (final task in widget.backgroundTasks) {
        if (completionAnchors[task.id] == message.id) addBackgroundTask(task);
      }
      final attachedPanels = conversation.processPanels
          .where(
            (value) =>
                value.anchorMessageId == message.id && _shouldShowPanel(value),
          )
          .toList(growable: false);
      for (final panel in attachedPanels) {
        attachedPanelIds.add(panel.id);
        children.add(const SizedBox(height: 14));
        children.add(
          _ProcessPanel(
            replayNow: widget.replayNow,
            onOpenUi: widget.readOnly ? null : widget.controller.expandOpenUi,
            key: ValueKey(panel.id),
            panel: panel,
            messages: _processMessagesFor(panel),
            subSessions: _subSessionsFor(panel),
            forceCollapsed: panel.id == questionnairePanelId,
          ),
        );
        if (panel.id == questionnairePanelId && inlineQuestionnaire != null) {
          children.add(const SizedBox(height: 14));
          children.add(questionnaireCard());
          questionnaireInserted = true;
        }
      }
      final followedByQuestionnaire =
          inlineQuestionnaire != null &&
          messageIndex == lastVisibleMessageIndex &&
          attachedPanels.isEmpty;
      children.add(
        SizedBox(
          height: followedByQuestionnaire
              ? 10
              : attachedPanels.isEmpty
              ? 26
              : 16,
        ),
      );
    }
    for (final panel in conversation.processPanels.where(
      (value) =>
          !attachedPanelIds.contains(value.id) && _shouldShowPanel(value),
    )) {
      children.add(
        _ProcessPanel(
          replayNow: widget.replayNow,
          onOpenUi: widget.readOnly ? null : widget.controller.expandOpenUi,
          key: ValueKey(panel.id),
          panel: panel,
          messages: _processMessagesFor(panel),
          subSessions: _subSessionsFor(panel),
          forceCollapsed: panel.id == questionnairePanelId,
        ),
      );
      if (panel.id == questionnairePanelId && inlineQuestionnaire != null) {
        children.add(const SizedBox(height: 14));
        children.add(questionnaireCard());
        questionnaireInserted = true;
      }
      children.add(const SizedBox(height: 26));
    }
    if (conversation.modelRecoveryNotice != null) {
      children.add(Text(conversation.modelRecoveryNotice!));
      children.add(const SizedBox(height: 14));
    }
    if (conversation.thinking) {
      children.add(const _RunningThinkingStatus());
      children.add(const SizedBox(height: 14));
    }
    if (inlineQuestionnaire != null && !questionnaireInserted) {
      children.add(questionnaireCard());
      children.add(const SizedBox(height: 26));
    }
    for (final task in widget.backgroundTasks) {
      if (!shownTaskIds.contains(task.id)) {
        addBackgroundTask(task);
        children.add(const SizedBox(height: 12));
      }
    }
    final jumpTargets = _jumpTargets();
    final activeJumpMessageIndex =
        jumpTargets.any(
          (target) => target.messageIndex == _activeJumpMessageIndex,
        )
        ? _activeJumpMessageIndex
        : null;
    if (jumpTargets.length >= 3) _scheduleJumpFocusUpdate(jumpTargets);
    return Stack(
      children: [
        KeyedSubtree(
          key: _scrollViewportKey,
          child: ListView(
            key: const ValueKey('thread-message-list'),
            controller: _scrollController,
            padding: const EdgeInsets.fromLTRB(34, 28, 34, 34),
            children: children,
          ),
        ),
        if (jumpTargets.length >= 3)
          Positioned(
            left: 5,
            top: 18,
            bottom: 18,
            child: _ThreadUserJumpRail(
              targets: jumpTargets,
              activeMessageIndex: activeJumpMessageIndex,
              onJump: _jumpToTarget,
            ),
          ),
        if (_showScrollToBottom)
          Positioned(
            right: 34,
            bottom: 12,
            child: _ThreadScrollToBottomButton(onTap: _scrollToBottom),
          ),
      ],
    );
  }

  bool _shouldShowPanel(RuntimeProcessPanel panel) {
    return panel.running ||
        panel.failed ||
        panel.activities.isNotEmpty ||
        _processMessagesFor(panel).isNotEmpty ||
        _subSessionsFor(panel).isNotEmpty;
  }

  RuntimeProcessPanel? _panelForMessage(ChatMessage message) {
    final messageIndex = conversation.messages.indexWhere(
      (value) => value.id == message.id,
    );
    if (messageIndex < 0) return null;
    RuntimeProcessPanel? result;
    var resultAnchorIndex = -1;
    for (final panel in conversation.processPanels) {
      final anchorIndex = conversation.messages.indexWhere(
        (value) => value.id == panel.anchorMessageId,
      );
      if (anchorIndex < 0 || anchorIndex >= messageIndex) continue;
      final hasLaterUser = conversation.messages
          .sublist(anchorIndex + 1, messageIndex)
          .any((value) => value.role == 'user');
      if (!hasLaterUser && anchorIndex > resultAnchorIndex) {
        result = panel;
        resultAnchorIndex = anchorIndex;
      }
    }
    return result;
  }

  List<ChatMessage> _processMessagesFor(RuntimeProcessPanel panel) {
    final anchorIndex = conversation.messages.indexWhere(
      (value) => value.id == panel.anchorMessageId,
    );
    if (anchorIndex < 0) return const [];
    var endIndex = conversation.messages.length;
    for (
      var index = anchorIndex + 1;
      index < conversation.messages.length;
      index++
    ) {
      if (conversation.messages[index].role == 'user') {
        endIndex = index;
        break;
      }
    }
    return [
      for (final message in conversation.messages.sublist(
        anchorIndex + 1,
        endIndex,
      ))
        if (message.role == 'assistant' &&
            (message.processOnly ||
                supersededOpenUiMessages(
                  conversation.messages,
                ).contains(message.id)))
          message,
    ];
  }

  List<Conversation> _subSessionsFor(RuntimeProcessPanel panel) {
    final parentSessionId = conversation.sessionId;
    final values = <Conversation>[
      for (final value in widget.subSessions)
        if (value.backgroundTaskState == null &&
            !widget.backgroundTasks.any((task) => task.id == value.runId) &&
            value.parentSessionId == parentSessionId &&
            (panel.runId.isEmpty || value.parentRunId == panel.runId))
          value,
    ];
    final includedSessionIds = {for (final value in values) value.sessionId};
    var added = true;
    while (added) {
      added = false;
      for (final value in widget.subSessions) {
        if (values.contains(value) ||
            !includedSessionIds.contains(value.parentSessionId)) {
          continue;
        }
        values.add(value);
        includedSessionIds.add(value.sessionId);
        added = true;
      }
    }
    return values;
  }
}

class _ThreadJumpTarget {
  const _ThreadJumpTarget({
    required this.messageIndex,
    required this.userLabel,
    required this.summaryLabel,
    required this.key,
  });

  final int messageIndex;
  final String userLabel;
  final String? summaryLabel;
  final GlobalKey key;
}

class _ThreadUserJumpRail extends StatelessWidget {
  const _ThreadUserJumpRail({
    required this.targets,
    required this.activeMessageIndex,
    required this.onJump,
  });

  final List<_ThreadJumpTarget> targets;
  final int? activeMessageIndex;
  final ValueChanged<_ThreadJumpTarget> onJump;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      key: const ValueKey('thread-user-jump-rail'),
      width: 42,
      child: LayoutBuilder(
        builder: (context, constraints) {
          final itemExtent = (constraints.maxHeight / targets.length).clamp(
            13.0,
            26.0,
          );
          return Align(
            alignment: Alignment.centerLeft,
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                for (final target in targets)
                  SizedBox(
                    height: itemExtent,
                    child: _ThreadUserJumpRailItem(
                      target: target,
                      active: target.messageIndex == activeMessageIndex,
                      onJump: onJump,
                    ),
                  ),
              ],
            ),
          );
        },
      ),
    );
  }
}

class _ThreadUserJumpRailItem extends StatefulWidget {
  const _ThreadUserJumpRailItem({
    required this.target,
    required this.active,
    required this.onJump,
  });

  final _ThreadJumpTarget target;
  final bool active;
  final ValueChanged<_ThreadJumpTarget> onJump;

  @override
  State<_ThreadUserJumpRailItem> createState() =>
      _ThreadUserJumpRailItemState();
}

class _ThreadUserJumpRailItemState extends State<_ThreadUserJumpRailItem> {
  bool _hovered = false;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final dark = Theme.of(context).brightness == Brightness.dark;
    final highlighted = widget.active || _hovered;
    final lineColor = highlighted
        ? colors.onSurface
        : colors.onSurfaceVariant.withValues(alpha: dark ? 0.42 : 0.5);
    return MouseRegion(
      key: ValueKey<String>(
        'thread-user-jump-marker-${widget.target.messageIndex}',
      ),
      cursor: SystemMouseCursors.click,
      onEnter: (_) => setState(() => _hovered = true),
      onExit: (_) => setState(() => _hovered = false),
      child: GestureDetector(
        behavior: HitTestBehavior.translucent,
        onTap: () => widget.onJump(widget.target),
        child: OverflowBox(
          alignment: Alignment.centerLeft,
          minWidth: 42,
          maxWidth: 430,
          minHeight: 0,
          maxHeight: 96,
          child: SizedBox(
            width: 430,
            height: 96,
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                AnimatedContainer(
                  key: ValueKey<String>(
                    'thread-user-jump-line-${widget.target.messageIndex}',
                  ),
                  duration: const Duration(milliseconds: 160),
                  curve: Curves.easeOutCubic,
                  width: _hovered ? 24 : 8,
                  height: _hovered ? 2.6 : 2,
                  decoration: BoxDecoration(
                    color: lineColor,
                    borderRadius: BorderRadius.circular(999),
                  ),
                ),
                const SizedBox(width: 8),
                IgnorePointer(
                  child: AnimatedOpacity(
                    duration: const Duration(milliseconds: 140),
                    opacity: _hovered ? 1 : 0,
                    child: GlassCard(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 14,
                        vertical: 10,
                      ),
                      shape: const LiquidRoundedRectangle(borderRadius: 10),
                      useOwnLayer: true,
                      settings: desktopSidebarGlassSettings(context),
                      child: ConstrainedBox(
                        constraints: const BoxConstraints(maxWidth: 330),
                        child: Column(
                          mainAxisSize: MainAxisSize.min,
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              widget.target.userLabel,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: Theme.of(context).textTheme.labelLarge
                                  ?.copyWith(
                                    color: colors.onSurface,
                                    fontWeight: FontWeight.w700,
                                  ),
                            ),
                            if (widget.target.summaryLabel != null) ...[
                              const SizedBox(height: 4),
                              Text(
                                widget.target.summaryLabel!,
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style: Theme.of(context).textTheme.labelMedium
                                    ?.copyWith(
                                      color: colors.onSurfaceVariant,
                                      fontWeight: FontWeight.w600,
                                    ),
                              ),
                            ],
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

String _threadJumpLabel(String text, {int limit = 34}) {
  final collapsed = text
      .replaceAll('\r\n', '\n')
      .split('\n')
      .where((line) => line.trim() != '[image]')
      .join(' ')
      .replaceAll(RegExp(r'\s+'), ' ')
      .trim();
  if (collapsed.isEmpty) return 'User';
  if (collapsed.length <= limit) return collapsed;
  return '${collapsed.substring(0, limit)}...';
}

String? _threadJumpSummaryLabel(List<ChatMessage> messages, int userIndex) {
  String? summary;
  for (var index = userIndex + 1; index < messages.length; index++) {
    final message = messages[index];
    if (message.role == 'user') break;
    if (message.role != 'assistant' || message.processOnly) continue;
    final collapsed = message.text.replaceAll(RegExp(r'\s+'), ' ').trim();
    if (collapsed.isNotEmpty) {
      summary = _threadJumpLabel(collapsed, limit: 56);
    }
  }
  return summary;
}

class _RunningThinkingStatus extends StatefulWidget {
  const _RunningThinkingStatus();

  @override
  State<_RunningThinkingStatus> createState() => _RunningThinkingStatusState();
}

class _RunningThinkingStatusState extends State<_RunningThinkingStatus> {
  late final Timer _timer;
  var _dotCount = 1;

  @override
  void initState() {
    super.initState();
    _timer = Timer.periodic(const Duration(milliseconds: 420), (_) {
      if (mounted) setState(() => _dotCount = (_dotCount % 3) + 1);
    });
  }

  @override
  void dispose() {
    _timer.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final label =
        '${context.l10n.text('workspace.thinking')}'
        '${'.' * _dotCount}';
    return Semantics(
      key: const ValueKey('thread-thinking-status'),
      liveRegion: true,
      label: context.l10n.text('workspace.thinking'),
      child: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 760),
          child: Align(
            alignment: Alignment.centerLeft,
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                CupertinoActivityIndicator(
                  radius: 7,
                  color: colors.onSurfaceVariant,
                ),
                const SizedBox(width: 9),
                Text(
                  label,
                  style: Theme.of(context).textTheme.bodyMedium?.copyWith(
                    color: colors.onSurface.withValues(alpha: 0.82),
                    fontWeight: FontWeight.w600,
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
