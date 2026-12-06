/**
 * 结果页的「口径版本」一行（T22/P2，计划 v2 决策 5）。
 *
 * - 有 profile_version（T21 起冻结的任务）：`口径版本 v<指纹> · 默认口径 / 自定义口径：名称`
 *   「默认」与「自定义」不写死指纹，来自 GET /api/v1/eval-profiles 的 builtin_default_fingerprint。
 * - 没有 profile_version（T21 之前的旧任务）：显示「口径：历史默认（未冻结）」，不报错、不猜测。
 * - 档案接口失败不阻塞结果页：只显示指纹，不显示默认/自定义标签。
 */
import { useEffect, useState } from "react";
import { classifyProfileVersion, fetchEvalProfiles, profileNameForVersion } from "../api/evalProfile";
import type { EvalProfilesResponse } from "../api/evalProfile";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

interface Props {
  /** result.scoring.profile_version —— 旧任务没有这个字段 */
  profileVersion?: string | null;
}

export default function ProfileVersionLine({ profileVersion }: Props) {
  const { t } = useLang();
  const { isDark } = useColorMode();
  const [profiles, setProfiles] = useState<EvalProfilesResponse | null>(null);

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

  if (!profileVersion) {
    return (
      <p className={`text-xs ${muted}`} data-testid="profile-version-line">
        {t("eval_profile_legacy")}
      </p>
    );
  }

  const versionText = t("eval_profile_version").replace("%VERSION%", profileVersion);
  const kind = classifyProfileVersion(profileVersion, profiles);
  let label = "";
  if (kind === "builtin") {
    label = t("eval_profile_builtin");
  } else if (kind === "custom") {
    const name = profileNameForVersion(profileVersion, profiles);
    label = name
      ? t("eval_profile_custom_named").replace("%NAME%", name)
      : t("eval_profile_custom");
  }

  return (
    <p className={`text-xs ${muted}`} data-testid="profile-version-line">
      {versionText}
      {label ? <span className="ml-1"> · {label}</span> : null}
    </p>
  );
}
