import {RECIPE_FIELD} from './constants.ts';

type OriginalRecipe = {present: boolean; value: unknown};
type OwnedBody = {body: string; original: OriginalRecipe};

export class RecipeOwnership {
  private body: OwnedBody | undefined;
  private revision = 0;
  private committedRevision = 0;
  private readonly pending = new Map<number, OwnedBody | undefined>();

  private find(body: string | undefined): OwnedBody | undefined {
    if (body === undefined) return undefined;
    return [...this.pending.values()].reverse().find(item => item?.body === body) ??
      (this.body?.body === body ? this.body : undefined);
  }

  owns(body: string | undefined): boolean {
    return this.find(body) !== undefined;
  }

  restore(current: string | undefined, body: Record<string, unknown>): void {
    const original = this.find(current)?.original;
    if (!original) return;
    if (original.present) body[RECIPE_FIELD] = original.value;
    else delete body[RECIPE_FIELD];
  }

  async write(body: string, ownsRecipe: boolean, write: () => Promise<void>, current: string | undefined, prior: Record<string, unknown>): Promise<void> {
    const revision = ++this.revision;
    const original = this.find(current)?.original ?? {present: RECIPE_FIELD in prior, value: prior[RECIPE_FIELD]};
    this.pending.set(revision, ownsRecipe ? {body, original} : undefined);
    try {
      await write();
      if (this.pending.has(revision) && revision > this.committedRevision) {
        this.body = this.pending.get(revision);
        this.committedRevision = revision;
      }
    } finally {
      this.pending.delete(revision);
    }
  }

  clear(): void {
    this.body = undefined;
    this.pending.clear();
  }
}
