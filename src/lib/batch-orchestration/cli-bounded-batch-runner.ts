import {
  createBatchContract,
  runBoundedBatch,
  withBatchRunLock,
  type BatchJsonValue,
  type BatchResumeItem,
  type BatchRunResult,
  type RunBoundedBatchOptions,
} from "@tiangong-lca/cli/batch";

export type RunLockedCliBatchOptions<
  TInput,
  TOutput,
  TIdentity extends BatchJsonValue,
  TExclusiveKey extends string = string,
> = Omit<
  RunBoundedBatchOptions<TInput, TOutput, TIdentity, TExclusiveKey>,
  "contract" | "resume"
> & {
  runPath: string;
  reason: string;
  identity: TIdentity;
  content: BatchJsonValue;
  policy: BatchJsonValue;
  resumeItems?: readonly BatchResumeItem<TOutput>[];
  afterRun?: () => void;
};

export async function runLockedCliBatch<
  TInput,
  TOutput,
  TIdentity extends BatchJsonValue,
  TExclusiveKey extends string = string,
>(
  options: RunLockedCliBatchOptions<TInput, TOutput, TIdentity, TExclusiveKey>,
): Promise<BatchRunResult<TInput, TOutput, TIdentity>> {
  const { runPath, reason, identity, content, policy, resumeItems, afterRun, ...batchOptions } =
    options;
  const contract = createBatchContract({ identity, content, policy });
  return withBatchRunLock({ runPath, identity: contract.identity, reason }, async () => {
    const result = await runBoundedBatch<TInput, TOutput, TIdentity, TExclusiveKey>({
      ...batchOptions,
      contract,
      resume: resumeItems ? { contract, items: resumeItems } : undefined,
    });
    try {
      afterRun?.();
    } catch {
      // Best-effort post-batch hook; scheduling and ledgers remain authoritative.
    }
    return result;
  });
}
