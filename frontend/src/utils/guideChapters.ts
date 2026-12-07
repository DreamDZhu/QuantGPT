export const GUIDE_CHAPTERS = ["manual", "agent", "expr", "batch", "trouble"] as const;
export type GuideChapter = (typeof GUIDE_CHAPTERS)[number];

export function nextGuideChapter(chapter: GuideChapter, key: string): GuideChapter | undefined {
  if (key === "Home") return GUIDE_CHAPTERS[0];
  if (key === "End") return GUIDE_CHAPTERS[GUIDE_CHAPTERS.length - 1];
  const step = key === "ArrowRight" ? 1 : key === "ArrowLeft" ? -1 : 0;
  if (!step) return undefined;
  const count = GUIDE_CHAPTERS.length;
  return GUIDE_CHAPTERS[(GUIDE_CHAPTERS.indexOf(chapter) + step + count) % count];
}
