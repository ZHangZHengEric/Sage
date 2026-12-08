import { updateToolStates } from './tool-state.js'
import { HttpAgent } from '@ag-ui/client'
import { csrfHeaders } from '../auth.js'
import { createResumableFetch } from './resume.js'
import { interactionAfterEvent } from './interaction-state.js'

const AGENT_URL = '/api/agent'

class SageHttpAgent extends HttpAgent {
  /** The answer the next run carries, or null when it starts fresh work. */
  answer = null
  agentPackage = null
  notificationConnectionId = ''

  requestInit(input) {
    const init = { ...super.requestInit(input), credentials: 'same-origin' }
    if (!this.answer) {
      const body = JSON.parse(init.body)
      body.messages = body.messages.map(({ timestamp, timingRunId, ...message }) => message)
      return { ...init, body: JSON.stringify({ ...body, session_id: input.threadId, ...(this.notificationConnectionId ? { notification_connection_id: this.notificationConnectionId } : {}), ...(this.agentPackage ? { agent_package: this.agentPackage } : {}) }) }
    }
    // The resume endpoint takes an answer, not a Run: which of the pending
    // question's decisions this is, plus the run id of the stream it opens.
    // Which Run is waiting is the thread's to know, not the client's to say.
    return { ...init, body: JSON.stringify({ runId: input.runId, ...this.answer }) }
  }
}

export function messageForAguiError(event, fallback) {
  return event?.details?.failure_summary?.message || event?.message || fallback?.message || fallback || 'run failed'
}

function replaceStreamedContent({ event, messages }) {
  if (event.replace !== true) return
  return {
    messages: messages.map(message => message.id === event.messageId
      ? { ...message, content: event.delta } : message),
    stopPropagation: true,
  }
}

export function createAguiAgent({ onMessages, onError, onInteraction, onStarted, onSteerApplied, onRecovery, agentId = '' } = {}) {
  let interaction = null
  function updateInteraction(event) {
    const next = interactionAfterEvent(interaction, event)
    if (next !== interaction || event.type === 'RUN_STARTED') onInteraction?.(next)
    interaction = next
  }
  const agent = new SageHttpAgent({
    url: AGENT_URL,
    agentId,
    fetch: createResumableFetch(),
  })
  agent.subscribe({
    onRunStartedEvent() {
      updateInteraction({ type: 'RUN_STARTED' })
      onRecovery?.(null)
      onStarted?.()
    },
    onMessagesChanged({ messages }) {
      onMessages?.([...messages])
    },
    onTextMessageStartEvent({ event, messages }) {
      const { messageId, role = "assistant", timestamp, name, subagentRunId } = event;
      const timingRunId = event.rawEvent?.run_id;
      if (timestamp === undefined && !timingRunId) return;
      const details = { timestamp, ...(timingRunId ? { timingRunId } : {}) };
      const existing = messages.find((message) => message.id === messageId);
      return {
        messages: existing
          ? messages.map((message) =>
              message.id === messageId && message.role === role ? { ...message, ...details } : message,
            )
          : [...messages, { id: messageId, role, content: "", name, subagentRunId, ...details }],
      };
    },
    onTextMessageContentEvent: replaceStreamedContent,
    onReasoningMessageStartEvent({ event, messages }) {
      const existing = messages.find(message => message.id === event.messageId)
      return { messages: existing
        ? messages.map(message => message.id === event.messageId
          ? { ...message, reasoningStreaming: true } : message)
        : [...messages, { id: event.messageId, role: 'reasoning', content: '', reasoningStreaming: true }] }
    },
    onReasoningMessageContentEvent: replaceStreamedContent,
    onReasoningMessageEndEvent({ event, messages }) {
      return { messages: messages.map(message => message.id === event.messageId
        ? { ...message, reasoningStreaming: false } : message) }
    },
    onToolCallEndEvent({ event, messages }) {
      return { messages: updateToolStates(messages, event) }
    },
    onToolCallResultEvent({ event, messages }) {
      return { messages: updateToolStates(messages, event) }
    },
    onCustomEvent({ event, messages }) {
      updateInteraction(event)
      if (event?.name === 'sage.step.retry_scheduled') onRecovery?.(event.value?.error?.metadata?.recovery || null)
      if (['sage.step.completed', 'sage.step.recovery_completed', 'sage.run.cancelled'].includes(event?.name)) onRecovery?.(null)
      if (event?.name === 'sage.steer.applied') {
        onSteerApplied?.(event.value?.steer_id)
      }
      return { messages: updateToolStates(messages, event) }
    },
    onRunFinishedEvent() { onRecovery?.(null) },
    onRunErrorEvent({ event }) {
      onRecovery?.(null)
      updateInteraction(event)
      onError?.(messageForAguiError(event))
    },
    onRunFailed({ error }) {
      onRecovery?.(null)
      onError?.(messageForAguiError(error, error))
    },
  })
  return agent
}

export async function runAgui(agent, { threadId, runId, message, agentId = '', agentPackage = null, notificationConnectionId = '' }) {
  agent.headers = csrfHeaders()
  agent.threadId = threadId
  agent.agentPackage = agentPackage
  agent.notificationConnectionId = notificationConnectionId
  agent.url = agentPackage ? '/api/agent-package' : AGENT_URL
  agent.addMessage(message)
  return agent.runAgent({
    runId,
    tools: [],
    context: [],
    forwardedProps: { agentId },
  })
}

export async function resumeAgui(agent, { threadId, runId, decision, payload = {} }) {
  agent.headers = csrfHeaders()
  agent.threadId = threadId
  agent.url = `/api/threads/${encodeURIComponent(threadId)}/resume`
  agent.answer = { decision, payload }
  try {
    return await agent.runAgent({ runId, tools: [], context: [] })
  } finally {
    agent.url = agent.agentPackage ? '/api/agent-package' : AGENT_URL
    agent.answer = null
  }
}
