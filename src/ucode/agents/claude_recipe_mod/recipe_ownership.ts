export class RecipeOwnership {
  private body: string | undefined;
  private revision = 0;
  private committedRevision = 0;
  private readonly pending = new Map<number, string | undefined>();

  owns(body: string | undefined): boolean {
    return body !== undefined && (body === this.body || [...this.pending.values()].includes(body));
  }

  async write(body: string, ownsRecipe: boolean, write: () => Promise<void>): Promise<void> {
    const revision = ++this.revision;
    this.pending.set(revision, ownsRecipe ? body : undefined);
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
