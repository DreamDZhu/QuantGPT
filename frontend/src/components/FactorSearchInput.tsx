import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

export default function FactorSearchInput({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const { t } = useLang();
  const { isDark } = useColorMode();
  const label = t("fl_search_placeholder");
  return <input type="search" value={value} onChange={(event) => onChange(event.target.value)}
    placeholder={label} aria-label={label}
    className={`block w-full rounded-lg border px-3 py-2 text-sm ${isDark
      ? "border-gray-700 bg-gray-800 text-gray-100" : "border-gray-200 bg-white text-gray-900"}`} />;
}
