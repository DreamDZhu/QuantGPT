import type { FactorCategory } from "../api/factorLibrary";

/**
 * 因子分类 → LangContext 文案键（cat_momentum / cat_reversal / ...）。
 * 因子库页、回测页导入、研究总览「保存因子」共用这一张表，避免三处各写一份。
 */
export const CATEGORY_LABEL_KEY: Record<FactorCategory, string> = {
  momentum: "cat_momentum",
  reversal: "cat_reversal",
  volatility: "cat_volatility",
  volume_price: "cat_volume_price",
  fundamental: "cat_fundamental",
  custom: "cat_custom",
};

export function categoryLabel(t: (key: string) => string, category: FactorCategory): string {
  return t(CATEGORY_LABEL_KEY[category] ?? category);
}
