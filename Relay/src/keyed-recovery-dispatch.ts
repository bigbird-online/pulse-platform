/** One complete recovery flow per address; a stuck address does not hold a global scan. */
export function createKeyedRecoveryDispatch(
  recover: (poolKey: string) => Promise<unknown>,
  failed: (poolKey: string, error: unknown) => void,
) {
  const active = new Map<string, Promise<unknown>>();
  return {
    start(keys: Iterable<string>): void {
      for (const key of keys) {
        if (active.has(key)) continue;
        const task = Promise.resolve().then(() => recover(key)).catch(error => failed(key, error))
          .finally(() => { if (active.get(key) === task) active.delete(key); });
        active.set(key, task);
      }
    },
    activeKeys(): string[] { return [...active.keys()]; },
  };
}
