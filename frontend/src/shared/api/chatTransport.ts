import { API_BASE_URL } from './config';
import { parseSSEJson } from './sse';
import { parseChatEvent } from './chatEventSchema';
import { authorizedFetch } from './httpClient';
import type { ChatEvent, RAGStreamRequest } from '../types/chat';

export interface ChatTransport {
  sendMessage(payload: RAGStreamRequest, signal?: AbortSignal): AsyncGenerator<ChatEvent>;
}

interface RAGQueryResponse {
  answer: string;
  sources?: Array<Record<string, unknown>>;
  retrieved_count?: number;
  prompt_context_count?: number;
  timings_ms?: Record<string, number>;
}

interface AgentQueryResponse {
  answer: string;
  mode?: 'qa' | 'qa_action' | 'action_only';
  sources?: Array<Record<string, unknown>>;
  ticket?: Record<string, unknown> | null;
}

const STREAMING_PROVIDERS = new Set(['local', 'openrouter']);

function toSourceEventPayload(source: Record<string, unknown>, index: number) {
  const chunkMetadata = (source.chunk_metadata as Record<string, unknown> | undefined) ?? {};
  const docMetadata = (source.doc_metadata as Record<string, unknown> | undefined) ?? {};

  const title =
    (docMetadata.title as string | undefined) ||
    (chunkMetadata.section as string | undefined) ||
    (chunkMetadata.heading as string | undefined) ||
    (source.source_id as string | undefined) ||
    `Source ${index + 1}`;
  const content = typeof source.content === 'string' ? source.content : '';
  const snippet = content.length > 320 ? `${content.slice(0, 317)}...` : content;

  return {
    id: String(source.chunk_id ?? source.id ?? `source-${index + 1}`),
    title,
    snippet,
    score: Number(source.similarity ?? source.score ?? 0),
    metadata: source,
  };
}

export class SseChatTransport implements ChatTransport {
  async *sendMessage(payload: RAGStreamRequest, signal?: AbortSignal): AsyncGenerator<ChatEvent> {
    if (STREAMING_PROVIDERS.has(payload.llm_provider)) {
      const response = await authorizedFetch(`${API_BASE_URL}/rag/query/stream/events`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(payload),
        signal,
      });

      if (!response.ok) {
        let detail = `Request failed with status ${response.status}`;
        try {
          const body = await response.json();
          detail = body?.detail ?? detail;
        } catch {
          // Keep fallback detail.
        }

        throw new Error(detail);
      }

      for await (const event of parseSSEJson(response, parseChatEvent, signal)) {
        yield event;
      }
      return;
    }

    const useAgentEndpoint = payload.llm_provider === 'openai';
    const endpoint = useAgentEndpoint ? `${API_BASE_URL}/agent/query` : `${API_BASE_URL}/rag/query`;
    const response = await authorizedFetch(endpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
      signal,
    });

    if (!response.ok) {
      let detail = `Request failed with status ${response.status}`;
      try {
        const body = await response.json();
        detail = body?.detail ?? detail;
      } catch {
        // Keep fallback detail.
      }
      throw new Error(detail);
    }

    const body = (await response.json()) as RAGQueryResponse | AgentQueryResponse;
    yield {
      type: 'status',
      data: {
        stage: 'generation',
        state: 'start',
        label: 'Generating response',
      },
    };

    const sources = body.sources ?? [];
    if (sources.length > 0) {
      yield {
        type: 'status',
        data: {
          stage: 'retrieval',
          state: 'done',
          label: 'Relevant chunks retrieved',
          meta: { retrieved_count: sources.length },
        },
      };
    }
    for (let i = 0; i < sources.length; i += 1) {
      const source = sources[i];
      if (source && typeof source === 'object') {
        yield {
          type: 'source',
          data: toSourceEventPayload(source as Record<string, unknown>, i),
        };
      }
    }

    const ticket = (body as AgentQueryResponse).ticket;
    if (ticket && typeof ticket === 'object') {
      const link = typeof ticket.link === 'string' ? ticket.link : '';
      const ticketId = typeof ticket.ticket_id === 'string' ? ticket.ticket_id : 'TRAINING-TICKET';
      yield {
        type: 'source',
        data: {
          id: ticketId,
          title: `Training Ticket ${ticketId}`,
          snippet: link || 'Ticket created successfully',
          score: 1,
          metadata: ticket,
        },
      };
    }

    let finalAnswer = body.answer ?? '';
    if (ticket && typeof ticket === 'object' && typeof ticket.link === 'string' && ticket.link) {
      finalAnswer = `${finalAnswer}\n\nTicket Link: ${ticket.link}`;
    }

    const timingsMs =
      'timings_ms' in body && body.timings_ms && typeof body.timings_ms === 'object'
        ? body.timings_ms
        : {};
    const retrievedCount =
      'retrieved_count' in body && typeof body.retrieved_count === 'number'
        ? body.retrieved_count
        : sources.length;
    const promptContextCount =
      'prompt_context_count' in body && typeof body.prompt_context_count === 'number'
        ? body.prompt_context_count
        : 0;

    yield {
      type: 'final',
      data: {
        answer: finalAnswer,
        timings_ms: timingsMs,
        retrieved_count: retrievedCount,
        prompt_context_count: promptContextCount,
      },
    };
    yield {
      type: 'status',
      data: {
        stage: 'generation',
        state: 'done',
        label: 'Generation complete',
      },
    };
    yield {
      type: 'done',
      data: {},
    }
  }
}

export const chatTransport: ChatTransport = new SseChatTransport();
