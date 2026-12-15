/** Capability set negotiated by `hello`. */

/** Explicit context compaction (`session.compact`), reduction progress,
 *  summary artifacts/history and the policy block are available. */
export const FEATURE_CONTEXT_COMPACT = "context.compact";

/** Phase 3: `session.compaction.delete_last` and `compaction.removed`. */
export const FEATURE_CONTEXT_COMPACT_MANAGE = "context.compact.manage";

export class FeatureSet {
  private readonly names: Set<string>;

  constructor(names: readonly string[]) {
    this.names = new Set(names);
  }

  has(name: string): boolean {
    return this.names.has(name);
  }

  get size(): number {
    return this.names.size;
  }

  toArray(): string[] {
    return [...this.names];
  }
}
