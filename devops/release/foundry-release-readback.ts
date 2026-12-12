export type FoundryReadbackResource = "metadata" | "tarball" | "attestations" | "unknown";
/** Only transport visibility failures may be retried; verification errors remain terminal. */
export class TransientFoundryReadbackError extends Error {
  readonly resource: FoundryReadbackResource;
  constructor(message: string, resource: FoundryReadbackResource = "unknown") {
    super(message);
    this.resource = resource;
  }
}
export interface FoundryReadbackObservation {
  readonly schema: "tiangong-foundry.npm-readback-attempt.v1";
  readonly attempt: number;
  readonly elapsed_ms: number;
  readonly budget_ms: number;
  readonly status: "verified" | "retry" | "failed";
  readonly resource: FoundryReadbackResource;
  readonly retry_delay_ms: number;
}
export async function readBackWithBudget<T>(
  read: () => Promise<T>,
  options: {
    now?: () => number;
    sleep?: (milliseconds: number) => Promise<void>;
    budgetMs?: number;
    observe?: (event: FoundryReadbackObservation) => void;
  } = {},
): Promise<T> {
  const now = options.now ?? Date.now;
  const sleep =
    options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const observe =
    options.observe ??
    ((event: FoundryReadbackObservation) => {
      process.stderr.write(`${JSON.stringify(event)}\n`);
    });
  const budget = options.budgetMs ?? 240000;
  if (!Number.isSafeInteger(budget) || budget < 0 || budget > 240000)
    throw new Error("Invalid registry readback budget.");
  const started = now();
  const deadline = started + budget;
  const report = (
    attempt: number,
    status: FoundryReadbackObservation["status"],
    resource: FoundryReadbackResource,
    delay: number,
  ) => {
    observe({
      schema: "tiangong-foundry.npm-readback-attempt.v1",
      attempt,
      elapsed_ms: now() - started,
      budget_ms: budget,
      status,
      resource,
      retry_delay_ms: delay,
    });
  };
  for (let attempt = 0; ; attempt++) {
    try {
      const result = await read();
      report(attempt + 1, "verified", "unknown", 0);
      return result;
    } catch (error) {
      const transient = error instanceof TransientFoundryReadbackError;
      const resource = transient ? error.resource : "unknown";
      const delay = Math.min(5000 * 2 ** attempt, 60000);
      if (!transient || attempt >= 10 || now() + delay >= deadline) {
        report(attempt + 1, "failed", resource, 0);
        throw error;
      }
      report(attempt + 1, "retry", resource, delay);
      await sleep(delay);
      if (now() >= deadline) {
        report(attempt + 1, "failed", resource, 0);
        throw error;
      }
    }
  }
}
