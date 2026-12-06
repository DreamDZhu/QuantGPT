/**
 * 结果页的「口径版本」一行（T22/P2，计划 v2 决策 5）。
 *
 * - 有 profile_version（T21 起冻结的任务）：`口径版本 v<指纹> · 默认口径 / 自定义口径：名称`
 *   「默认」与「自定义」不写死指纹，来自 GET /api/v1/eval-profiles 的 builtin_default_fingerprint。
 * - 没有 profile_version（T21 之前的旧任务）：显示「口径：历史默认（未冻结）」，不报错、不猜测。
 * - 档案接口失败不阻塞结果页：只显示指纹，不显示默认/自定义标签。
 * - T24(P4)：行尾加「口径」入口，打开 EvalProfileEditor（列表/新建/编辑/激活/删除/preview 对照）；
 *   taskId 只用于让 preview 自动带入当前任务，编辑器不写回任务结果。
 */
import { useEffect, useState } from "react";
import { classifyProfileVersion, fetchEvalProfiles, profileNameForVersion } from "../api/evalProfile";
import type { EvalProfilesResponse } from "../api/evalProfile";
import EvalProfileEditor from "./EvalProfileEditor";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

interface Props {
  /** result.scoring.profile_version —— 旧任务没有这个字段 */
  profileVersion?: string | null;
  /** 当前任务 id：preview 自动带入用（不传也能开，preview 里可手填） */
  taskId?: string | null;
}

export default function ProfileVersionLine({ profileVersion, taskId }: Props) {
  const { t } = useLang();
  const { isDark } = useColorMode();
  const [profiles, setProfiles] = useState<EvalProfilesResponse | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    fetchEvalProfiles()
      .then((data) => {
        if (!cancelled) setProfiles(data);
      })
      .catch(() => {
        // 拿不到档案也要照常显示版本号；不因此让结果页报错
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const muted = isDark ? "text-gray-400" : "text-gray-500";
  const entryClass = `px-2 py-0.5 rounded border text-[11px] font-medium transition-colors ${
    isDark
      ? "border-gray-700 text-gray-300 hover:bg-gray-800"
      : "border-gray-200 text-gray-600 hover:bg-gray-100"
  }`;

  let lineText = t("eval_profile_legacy");
  if (profileVersion) {
    lineText = t("eval_profile_version").replace("%VERSION%", profileVersion);
    const kind = classifyProfileVersion(profileVersion, profiles);
    if (kind === "builtin") {
      lineText += ` · ${t("eval_profile_builtin")}`;
    } else if (kind === "custom") {
      const name = profileNameForVersion(profileVersion, profiles);
      lineText += ` · ${name ? t("eval_profile_custom_named").replace("%NAME%", name) : t("eval_profile_custom")}`;
    }
  }

  return (
    <>
      <div className="flex flex-wrap items-center gap-2" data-testid="profile-version-row">
        <p className={`text-xs ${muted}`} data-testid="profile-version-line">
          {lineText}
        </p>
        <button
          type="button"
          className={entryClass}
          onClick={() => setEditorOpen(true)}
          data-testid="profile-editor-entry"
        >
          {t("eval_profile_open_editor")}
        </button>
      </div>
      {editorOpen && <EvalProfileEditor taskId={taskId ?? null} onClose={() => setEditorOpen(false)} />}
    </>
  );
}
