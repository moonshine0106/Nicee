import { ACTIVE_PROVIDERS, type ModelCatalogEntry, type StageModelSelection } from "./types";

export function firstModelForProvider(catalog: ModelCatalogEntry[], provider: StageModelSelection["provider"]) {
  return catalog.find(m => m.provider === provider && m.available) ?? catalog.find(m => m.provider === provider);
}

// Recommend only catalog-confirmed choices. Use another provider for review if possible.
export function suggestModel(catalog: ModelCatalogEntry[], desired: StageModelSelection, review: boolean) {
  const live = ACTIVE_PROVIDERS.flatMap(p => catalog.filter(m => m.available && m.provider === p));
  const writer = live[0]?.provider;
  const choices = review && live.some(m => m.provider !== writer) ? live.filter(m => m.provider !== writer) : live;
  const model = choices.find(m => m.native_model === desired.native_model && m.provider === desired.provider) ??
    choices.find(m => m.provider === desired.provider) ?? choices[0];
  if (!model) return null;
  const reasoning = model.supported_reasoning_levels;
  return { provider: model.provider, native_model: model.native_model,
    reasoning_level: reasoning.includes(desired.reasoning_level) ? desired.reasoning_level : reasoning[0] ?? "medium" };
}

export function missingModel(catalog: ModelCatalogEntry[], model: StageModelSelection) {
  return !catalog.some(m => m.available && m.provider === model.provider && m.native_model === model.native_model);
}
