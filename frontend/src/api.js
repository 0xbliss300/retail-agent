import { setConversationAccount } from "./storage.js";

// 开发时经 Vite 代理走 /api；构建后由 FastAPI 直接托管，接口在根路径。
const BASE = import.meta.env.VITE_API_BASE ?? (import.meta.env.DEV ? "/api" : "");
let workspaceAccount = null;

export function setWorkspaceAccount(userId) {
  workspaceAccount = userId;
  setConversationAccount(userId);
}

async function request(path, options = {}) {
  const headers = new Headers(options.headers);
  if (workspaceAccount && path !== "/auth/login" && path !== "/auth/me") {
    headers.set("X-RetailOps-Account", workspaceAccount);
  }
  const response = await fetch(`${BASE}${path}`, { ...options, headers });
  if (!response.ok) {
    if (response.status === 401 && workspaceAccount && path !== "/auth/login") {
      setWorkspaceAccount(null);
      window.location.replace("/login");
    }
    throw await toError(response);
  }
  return response;
}

async function toError(response) {
  let detail = null;
  try {
    detail = (await response.json())?.detail;
  } catch {
    // 非 JSON 错误响应直接使用默认文案。
  }
  const isObject = detail !== null && typeof detail === "object";
  const error = new Error(isObject && detail.message ? detail.message : "请求失败，请稍后重试。");
  error.code = isObject ? detail.error : undefined;
  error.status = response.status;
  return error;
}

export async function get(path) {
  const response = await request(path);
  return response.json();
}

export async function post(path, body, { signal } = {}) {
  const response = await request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
    signal,
  });
  return response.json();
}

export function streamChat({ message, sessionId, threadId, onToken, onCheckpoint }) {
  return postChatStream("/chat/stream", {
    message,
    session_id: sessionId ?? null,
    thread_id: threadId ?? null,
  }, { onToken, onCheckpoint });
}

export function resumeChatStream(checkpoint) {
  return postChatStream("/chat/stream/resume", checkpoint);
}

function streamInterrupted(cause) {
  const error = new Error("连接已中断，未收到完整回复。", { cause });
  error.code = "STREAM_INTERRUPTED";
  return error;
}

async function postChatStream(path, body, { onToken, onCheckpoint } = {}) {
  const response = await request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.body) throw new Error("当前浏览器不支持流式响应。");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let receivedDone = false;

  try {
    while (true) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (error) {
        throw streamInterrupted(error);
      }
      if (chunk.done) throw streamInterrupted();
      buffer += decoder.decode(chunk.value, { stream: true });

      let boundary = buffer.indexOf("\n\n");
      while (boundary >= 0) {
        const raw = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        boundary = buffer.indexOf("\n\n");

        const eventName = /^event: (.+)$/m.exec(raw)?.[1];
        const dataLine = /^data: (.*)$/m.exec(raw)?.[1];
        if (!eventName || !dataLine) continue;

        const payload = JSON.parse(dataLine);
        if (eventName === "token") {
          onToken?.(payload.text);
        } else if (eventName === "checkpoint") {
          onCheckpoint?.(payload);
        } else if (eventName === "done") {
          receivedDone = true;
          return payload;
        } else if (eventName === "error") {
          const error = new Error(payload.message || "流式请求失败，请稍后重试。");
          error.code = payload.error;
          throw error;
        }
      }
    }
  } finally {
    if (!receivedDone) reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
