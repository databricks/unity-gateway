import {RecipeOwnership} from '../../src/ucode/agents/claude_recipe_mod/recipe_ownership.ts';

const ownership = new RecipeOwnership();
// @ts-expect-error Every write must supply the original body.
void ownership.write('ug', true, async () => {}, undefined);
