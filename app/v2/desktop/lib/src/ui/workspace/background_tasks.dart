part of '../workspace_screen.dart';

class _BackgroundTaskCard extends StatelessWidget {
  const _BackgroundTaskCard({
    required this.task,
    required this.onOpen,
    this.showActivity = false,
  });

  final BackgroundTask task;
  final VoidCallback onOpen;
  final bool showActivity;

  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.only(top: 8),
    child: GlassCard(
      width: double.infinity,
      padding: EdgeInsets.zero,
      shape: const LiquidRoundedRectangle(borderRadius: 12),
      child: InkWell(
        key: ValueKey('background-task:${task.id}'),
        borderRadius: BorderRadius.circular(12),
        onTap: onOpen,
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Row(
            children: [
              Icon(
                task.interaction == null
                    ? CupertinoIcons.list_bullet
                    : CupertinoIcons.exclamationmark_circle,
                size: 17,
              ),
              const SizedBox(width: 10),
              Expanded(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      task.title,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                    ),
                    if ((task.active || showActivity) &&
                        task.summary.isNotEmpty)
                      Text(
                        task.summary,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                    if (showActivity && task.latestActivity != null)
                      _BackgroundTaskLatestActivity(
                        activity: task.latestActivity!,
                      ),
                  ],
                ),
              ),
              const SizedBox(width: 10),
              Flexible(
                child: Text(
                  context.l10n.text('tasks.${task.state}'),
                  style: Theme.of(context).textTheme.labelMedium?.copyWith(
                    color: Theme.of(context).colorScheme.onSurfaceVariant,
                  ),
                ),
              ),
              const SizedBox(width: 6),
              Icon(
                CupertinoIcons.chevron_right,
                size: 12,
                color: Theme.of(context).colorScheme.onSurfaceVariant,
              ),
            ],
          ),
        ),
      ),
    ),
  );
}

class _BackgroundTaskLatestActivity extends StatelessWidget {
  const _BackgroundTaskLatestActivity({required this.activity});

  final Map<String, Object?> activity;

  @override
  Widget build(BuildContext context) {
    final tool = activity['tool_name']?.toString() ?? '';
    if (tool.isEmpty) return const SizedBox.shrink();
    final at = DateTime.tryParse(activity['at']?.toString() ?? '')?.toLocal();
    final time = at == null
        ? null
        : MaterialLocalizations.of(
            context,
          ).formatTimeOfDay(TimeOfDay.fromDateTime(at));
    final name = localizedToolName(tool, toolPresentationLanguage(context));
    final theme = Theme.of(context);
    return Padding(
      padding: const EdgeInsets.only(top: 3),
      child: Text(
        time == null ? name : '$name · $time',
        maxLines: 1,
        overflow: TextOverflow.ellipsis,
        style: theme.textTheme.labelSmall?.copyWith(
          color: theme.colorScheme.onSurfaceVariant,
        ),
      ),
    );
  }
}

class _BackgroundTaskInteraction extends StatefulWidget {
  const _BackgroundTaskInteraction({
    super.key,
    required this.task,
    required this.interaction,
    required this.controller,
    required this.onChanged,
    this.inline = false,
    this.onOpenTask,
  });

  final BackgroundTask task;
  final PendingInteraction interaction;
  final WorkspaceController controller;
  final Future<void> Function() onChanged;
  final bool inline;
  final VoidCallback? onOpenTask;

  @override
  State<_BackgroundTaskInteraction> createState() =>
      _BackgroundTaskInteractionState();
}

class _BackgroundTaskInteractionState
    extends State<_BackgroundTaskInteraction> {
  bool _failed = false;

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      _InteractionCard(
        interaction: widget.interaction,
        onOpenPlan: (_) {},
        backgroundTaskTitle: widget.inline ? widget.task.title : null,
        onOpenBackgroundTask: widget.onOpenTask,
        onReply: (decision, {text = '', payload = const {}}) async {
          setState(() => _failed = false);
          try {
            await widget.controller.replyBackgroundTask(
              widget.task,
              decision,
              text: text,
              payload: payload,
            );
          } on Object {
            if (mounted) setState(() => _failed = true);
          } finally {
            if (mounted) await widget.onChanged();
          }
        },
      ),
      if (_failed) Text(context.l10n.text('tasks.error')),
    ],
  );
}

class _BackgroundTaskFeed extends ChangeNotifier {
  _BackgroundTaskFeed(this.controller, this.onActivity) {
    controller.addListener(_followConversation);
    _followConversation();
    _timer = Timer.periodic(
      const Duration(seconds: 4),
      (_) => unawaited(load()),
    );
  }

  final WorkspaceController controller;
  final VoidCallback onActivity;
  late final Timer _timer;
  List<BackgroundTask> tasks = const [];
  BackgroundTask? selectedTask;
  String? nextCursor;
  bool loading = false;
  bool loaded = false;
  bool failed = false;
  bool _disposed = false;
  bool _loadedOlder = false;
  String? _sessionId;
  int _generation = 0;

  void _followConversation() {
    final sessionId = controller.selectedStudio == null
        ? controller.selectedConversation?.sessionId
        : null;
    if (_sessionId == sessionId) return;
    _sessionId = sessionId;
    _generation++;
    tasks = const [];
    selectedTask = null;
    nextCursor = null;
    loading = false;
    loaded = false;
    failed = false;
    _loadedOlder = false;
    notifyListeners();
    unawaited(load());
  }

  void select(BackgroundTask? task) {
    selectedTask = task;
    notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    controller.removeListener(_followConversation);
    _timer.cancel();
    super.dispose();
  }

  Future<void> load({bool more = false}) async {
    final sessionId = _sessionId;
    if (sessionId == null ||
        sessionId.isEmpty ||
        loading ||
        _disposed ||
        (more && nextCursor == null))
      return;
    final generation = _generation;
    loading = true;
    if (!loaded || more || failed) notifyListeners();
    try {
      final page = await controller.backgroundTasks(
        sessionId: sessionId,
        cursor: more ? nextCursor : null,
      );
      if (_disposed || generation != _generation) return;
      final previous = {for (final task in tasks) task.id: task};
      final reveal =
          !more &&
          page.items.any((task) {
            if (!loaded) return task.active;
            final old = previous[task.id];
            return old == null ||
                old.state != task.state ||
                old.summary != task.summary ||
                old.interaction?.id != task.interaction?.id ||
                old.latestActivity?['tool_name'] !=
                    task.latestActivity?['tool_name'];
          });
      if (more || !_loadedOlder) nextCursor = page.nextCursor;
      if (more) _loadedOlder = true;
      final incoming = {for (final task in page.items) task.id: task};
      tasks = more
          ? [
              ...tasks.where((task) => !incoming.containsKey(task.id)),
              ...page.items,
            ]
          : [
              ...page.items,
              if (_loadedOlder)
                ...tasks.where((task) => !incoming.containsKey(task.id)),
            ];
      loaded = true;
      failed = false;
      if (reveal) onActivity();
    } on Object {
      if (!_disposed && generation == _generation) failed = true;
    } finally {
      if (!_disposed && generation == _generation) {
        loading = false;
        notifyListeners();
      }
    }
  }

  bool get hasSession => _sessionId?.isNotEmpty == true;
}

class _BackgroundTasksPanelPlugin extends WorkspacePanelPluginBase {
  const _BackgroundTasksPanelPlugin();

  static const panelId = 'sage.workspace.tasks';

  @override
  String get id => panelId;

  @override
  IconData get icon => CupertinoIcons.list_bullet;

  @override
  String title(
    BuildContext context,
    WorkspacePanelServices services, {
    WorkspacePanelInstance? instance,
  }) => context.l10n.text('tasks.title');

  @override
  Widget build(BuildContext context, WorkspacePanelContext panelContext) {
    final feed = panelContext.services.read<_BackgroundTaskFeed>();
    return ColoredBox(
      key: const ValueKey('background-tasks-surface'),
      color: Theme.of(context).colorScheme.surface.withValues(alpha: 1),
      child: ListenableBuilder(
        listenable: feed,
        builder: (context, _) {
          if (feed.selectedTask case final task?) {
            return _BackgroundTaskDetails(
              key: ValueKey(task.id),
              initial: task,
              controller: feed.controller,
              onBack: () => feed.select(null),
            );
          }
          return ListView(
            key: const ValueKey('background-tasks-panel'),
            padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
            children: [
              for (final group in [
                (
                  'tasks.waiting_for_user',
                  feed.tasks.where((task) => task.state == 'waiting_for_user'),
                ),
                (
                  'tasks.active',
                  feed.tasks.where(
                    (task) => task.active && task.state != 'waiting_for_user',
                  ),
                ),
                ('tasks.finished', feed.tasks.where((task) => !task.active)),
              ])
                if (group.$2.isNotEmpty) ...[
                  Padding(
                    padding: const EdgeInsets.only(top: 10),
                    child: Text(
                      context.l10n.text(group.$1),
                      style: Theme.of(context).textTheme.titleSmall,
                    ),
                  ),
                  for (final task in group.$2)
                    _BackgroundTaskCard(
                      task: task,
                      onOpen: () => feed.select(task),
                      showActivity: true,
                    ),
                ],
              if (feed.failed)
                _TaskButton(
                  label: context.l10n.text('tasks.retry'),
                  onTap: feed.load,
                  compact: true,
                ),
              if (feed.loading && !feed.loaded)
                const Center(child: CircularProgressIndicator()),
              if (!feed.hasSession || (feed.loaded && feed.tasks.isEmpty))
                Text(context.l10n.text('tasks.empty')),
              if (feed.nextCursor != null)
                _TaskButton(
                  label: context.l10n.text('tasks.more'),
                  onTap: feed.loading ? null : () => feed.load(more: true),
                  compact: true,
                ),
            ],
          );
        },
      ),
    );
  }
}

class _BackgroundTaskDetails extends StatefulWidget {
  const _BackgroundTaskDetails({
    required this.initial,
    required this.controller,
    required this.onBack,
    super.key,
  });

  final BackgroundTask initial;
  final WorkspaceController controller;
  final VoidCallback onBack;

  @override
  State<_BackgroundTaskDetails> createState() => _BackgroundTaskDetailsState();
}

class _BackgroundTaskDetailsState extends State<_BackgroundTaskDetails> {
  final _instruction = TextEditingController();
  Timer? _timer;
  late BackgroundTask _task = widget.initial;
  bool _busy = false;
  bool _refreshing = false;
  bool _failed = false;

  @override
  void initState() {
    super.initState();
    unawaited(_refresh());
    _timer = Timer.periodic(const Duration(seconds: 4), (_) {
      if (_task.active) unawaited(_refresh());
    });
  }

  @override
  void dispose() {
    _timer?.cancel();
    _instruction.dispose();
    super.dispose();
  }

  Future<void> _refresh() async {
    if (_refreshing) return;
    _refreshing = true;
    try {
      final value = await widget.controller.backgroundTask(_task.id);
      if (mounted) setState(() => _task = value);
    } on Object {
      if (mounted) setState(() => _failed = true);
    } finally {
      _refreshing = false;
    }
  }

  Future<void> _perform(Future<void> Function() operation) async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _failed = false;
    });
    try {
      await operation();
      await _refresh();
    } on Object {
      if (mounted) setState(() => _failed = true);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final interaction = _task.interaction;
    return ListView(
      key: const ValueKey('background-task-detail-panel'),
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
      children: [
        Row(
          children: [
            IconButton(
              key: const ValueKey('background-task-detail-back'),
              tooltip: context.l10n.text('common.back'),
              icon: const Icon(CupertinoIcons.chevron_left, size: 16),
              onPressed: widget.onBack,
            ),
            Expanded(
              child: Text(
                _task.title,
                style: Theme.of(context).textTheme.titleMedium,
              ),
            ),
          ],
        ),
        Text(context.l10n.text('tasks.${_task.state}')),
        if (_task.brief.isNotEmpty) SelectableText(_task.brief),
        if (_task.sessionId != null && !widget.controller.viewingSubSession)
          Align(
            alignment: Alignment.centerLeft,
            child: _TaskButton(
              key: const ValueKey('background-task-open-session'),
              label: context.l10n.text('tasks.openSession'),
              compact: true,
              onTap: () => widget.controller.openBackgroundTaskSession(_task),
            ),
          ),
        if (interaction != null)
          _BackgroundTaskInteraction(
            key: ValueKey(interaction.id),
            task: _task,
            interaction: interaction,
            controller: widget.controller,
            onChanged: _refresh,
          ),
        if (_task.resultText.isNotEmpty)
          _ConversationMarkdown(data: _task.resultText)
        else if (_task.summary.isNotEmpty)
          _ConversationMarkdown(data: _task.summary),
        for (final artifact in _task.artifacts)
          _TaskButton(
            label: artifact['name']?.toString() ?? '',
            onTap: _busy
                ? null
                : () => _perform(
                    () => widget.controller.saveBackgroundArtifact(
                      _task.id,
                      artifact['artifact_id'] as String,
                      artifact['name'] as String,
                    ),
                  ),
          ),
        if (_task.active) ...[
          TextField(
            controller: _instruction,
            maxLength: 16000,
            decoration: InputDecoration(
              labelText: context.l10n.text('tasks.instruction'),
            ),
          ),
          Wrap(
            spacing: 12,
            runSpacing: 8,
            children: [
              _TaskButton(
                label: context.l10n.text('tasks.send'),
                onTap: _busy
                    ? null
                    : () => _perform(() async {
                        final text = _instruction.text.trim();
                        if (text.isEmpty) return;
                        await widget.controller.updateBackgroundTask(
                          _task.id,
                          text,
                        );
                        if (mounted) _instruction.clear();
                      }),
              ),
              _TaskButton(
                label: context.l10n.text('tasks.stop'),
                onTap: _busy
                    ? null
                    : () => _perform(
                        () => widget.controller.stopBackgroundTask(_task.id),
                      ),
              ),
            ],
          ),
        ],
        if (_failed) Text(context.l10n.text('tasks.error')),
      ],
    );
  }
}

class _TaskButton extends StatelessWidget {
  const _TaskButton({
    super.key,
    required this.label,
    required this.onTap,
    this.compact = false,
    this.quiet = false,
  });

  final String label;
  final VoidCallback? onTap;
  final bool compact;
  final bool quiet;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final button = GlassButton.custom(
      height: compact ? 32 : 56,
      shape: LiquidRoundedRectangle(borderRadius: compact ? 8 : 10),
      style: quiet ? GlassButtonStyle.transparent : GlassButtonStyle.filled,
      enabled: onTap != null,
      onTap: () => onTap?.call(),
      child: Padding(
        padding: EdgeInsets.symmetric(
          horizontal: compact ? 12 : 14,
          vertical: compact ? 0 : 8,
        ),
        child: Text(
          label,
          style: compact
              ? theme.textTheme.labelMedium?.copyWith(
                  color: quiet
                      ? theme.colorScheme.onSurfaceVariant
                      : theme.colorScheme.onSurface,
                )
              : null,
        ),
      ),
    );
    return Semantics(
      enabled: onTap != null,
      child: IgnorePointer(
        ignoring: onTap == null,
        child: Opacity(
          opacity: onTap == null ? 0.5 : 1,
          child: compact ? IntrinsicWidth(child: button) : button,
        ),
      ),
    );
  }
}
