import { mkdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

function failureFor(error) {
  if (!error || typeof error !== "object") return;
  if (error.name === "ProviderAuthError") {
    return { kind: "provider_auth", detail: "Provider authentication failed" };
  }
  if (error.name !== "APIError" || error.data?.isRetryable !== false) return;

  const status = error.data?.statusCode;
  const detail =
    Number.isInteger(status) && status >= 100 && status <= 599
      ? `Provider request failed (HTTP ${status})`
      : "Provider request failed";
  return { kind: "api", detail };
}

function failurePath(directory, terminalID) {
  return join(directory, `${terminalID}.json`);
}

function removeFailure(directory, terminalID) {
  try {
    rmSync(failurePath(directory, terminalID), { force: true });
  } catch {
    // A missing or inaccessible ledger must never affect the agent session.
  }
}

function writeFailure(directory, terminalID, failure) {
  try {
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    const target = failurePath(directory, terminalID);
    const temporary = join(
      directory,
      `.${terminalID}.${process.pid}.${Date.now()}.tmp`,
    );
    const record = JSON.stringify({
      terminal_id: terminalID,
      observed_at: new Date().toISOString(),
      kind: failure.kind,
      detail: failure.detail,
    });
    writeFileSync(temporary, `${record}\n`, { encoding: "utf8", mode: 0o600 });
    renameSync(temporary, target);
  } catch {
    // A ledger write is observational; OpenCode must remain able to report its own error.
  }
}

export const PrWatchSessionFailure = async ({ client }) => {
  const terminalID = process.env.CAO_TERMINAL_ID;
  const directory = process.env.PR_WATCH_SESSION_FAILURE_DIR;
  const pending = new Set();

  if (!terminalID || !directory) return {};

  return {
    event: async ({ event }) => {
      const sessionID = event.properties?.sessionID;
      if (typeof sessionID !== "string" || !sessionID) return;

      if (event.type === "session.error") {
        pending.add(sessionID);
        return;
      }
      if (event.type !== "session.idle" || !pending.has(sessionID)) return;

      pending.delete(sessionID);
      try {
        const result = await client.session.messages({
          path: { id: sessionID },
        });
        const messages = result.data;
        if (!Array.isArray(messages)) return;
        const assistant = [...messages]
          .reverse()
          .find((message) => message.info?.role === "assistant");
        const failure = failureFor(assistant?.info?.error);
        if (failure) writeFailure(directory, terminalID, failure);
        else removeFailure(directory, terminalID);
      } catch {
        // No ledger is safer than marking a healthy terminal failed on an unreadable session.
      }
    },
  };
};
