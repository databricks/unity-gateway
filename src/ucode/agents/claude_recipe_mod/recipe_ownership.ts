export class RecipeOwnership {
  private body: string | undefined;
  private revision = 0;

  owns(body: string | undefined): boolean {
    return body !== undefined && body === this.body;
  }

  async write(body: string, ownsRecipe: boolean, write: () => Promise<void>): Promise<void> {
    const previous = this.body, revision = ++this.revision;
    this.body = ownsRecipe ? body : undefined;
    try {
      await write();
    } catch (error) {
      if (this.revision === revision) this.body = previous;
      throw error;
    }
  }

  clear(): void {
    this.revision++;
    this.body = undefined;
  }
}
