/**
 * i18next initialization - imported before React renders.
 *
 * All translations are bundled inline (no lazy loading) since the
 * total corpus is small across 2 languages.
 */

import i18n from "i18next";
import LanguageDetector from "i18next-browser-languagedetector";
import { initReactI18next } from "react-i18next";
// English namespaces
import enAgent from "./locales/en/agent.json";
import enCloud115 from "./locales/en/cloud115.json"; // (fork)
import enCommon from "./locales/en/common.json";
import enConnections from "./locales/en/connections.json";
import enCoverMarks from "./locales/en/coverMarks.json"; // (fork)
import enDataUsage from "./locales/en/dataUsage.json";
import enDependencies from "./locales/en/dependencies.json"; // (fork)
import enManual from "./locales/en/manual.json";
import enNetworkCheck from "./locales/en/networkCheck.json";
import enFeeds from "./locales/en/feeds.json";
import enFileBrowser from "./locales/en/fileBrowser.json";
import enForum from "./locales/en/forum.json";
import enLibrary from "./locales/en/library.json";
import enLineage from "./locales/en/lineage.json";
import enLogs from "./locales/en/logs.json";
import enMetadata from "./locales/en/metadata.json";
import enNfoReviews from "./locales/en/nfoReviews.json";
import enPlugins from "./locales/en/plugins.json";
import enSavedQueries from "./locales/en/savedQueries.json";
import enSchedules from "./locales/en/schedules.json";
import enSeriesGaps from "./locales/en/seriesGaps.json";
import enSettings from "./locales/en/settings.json";
import enTasks from "./locales/en/tasks.json";
import enTranscode from "./locales/en/transcode.json"; // (fork)
import enUndo from "./locales/en/undo.json"; // (fork)
// Chinese (Simplified) namespaces - source language
import zhCNAgent from "./locales/zh-CN/agent.json";
import zhCNCloud115 from "./locales/zh-CN/cloud115.json"; // (fork)
import zhCNCommon from "./locales/zh-CN/common.json";
import zhCNConnections from "./locales/zh-CN/connections.json";
import zhCNCoverMarks from "./locales/zh-CN/coverMarks.json"; // (fork)
import zhCNDataUsage from "./locales/zh-CN/dataUsage.json";
import zhCNDependencies from "./locales/zh-CN/dependencies.json"; // (fork)
import zhCNManual from "./locales/zh-CN/manual.json";
import zhCNNetworkCheck from "./locales/zh-CN/networkCheck.json";
import zhCNFeeds from "./locales/zh-CN/feeds.json";
import zhCNFileBrowser from "./locales/zh-CN/fileBrowser.json";
import zhCNForum from "./locales/zh-CN/forum.json";
import zhCNLibrary from "./locales/zh-CN/library.json";
import zhCNLineage from "./locales/zh-CN/lineage.json";
import zhCNLogs from "./locales/zh-CN/logs.json";
import zhCNMetadata from "./locales/zh-CN/metadata.json";
import zhCNNfoReviews from "./locales/zh-CN/nfoReviews.json";
import zhCNPlugins from "./locales/zh-CN/plugins.json";
import zhCNSavedQueries from "./locales/zh-CN/savedQueries.json";
import zhCNSchedules from "./locales/zh-CN/schedules.json";
import zhCNSeriesGaps from "./locales/zh-CN/seriesGaps.json";
import zhCNSettings from "./locales/zh-CN/settings.json";
import zhCNTasks from "./locales/zh-CN/tasks.json";
import zhCNTranscode from "./locales/zh-CN/transcode.json"; // (fork)
import zhCNUndo from "./locales/zh-CN/undo.json"; // (fork)

export const defaultNS = "common";
export const supportedLanguages = ["zh-CN", "en"] as const;

export const resources = {
  "zh-CN": {
    common: zhCNCommon,
    cloud115: zhCNCloud115, // (fork)
    connections: zhCNConnections,
    coverMarks: zhCNCoverMarks, // (fork)
    dataUsage: zhCNDataUsage,
    manual: zhCNManual,
    networkCheck: zhCNNetworkCheck,
    feeds: zhCNFeeds,
    fileBrowser: zhCNFileBrowser,
    forum: zhCNForum,
    library: zhCNLibrary,
    lineage: zhCNLineage,
    metadata: zhCNMetadata,
    plugins: zhCNPlugins,
    tasks: zhCNTasks,
    undo: zhCNUndo,
    settings: zhCNSettings,
    schedules: zhCNSchedules,
    savedQueries: zhCNSavedQueries,
    logs: zhCNLogs,
    nfoReviews: zhCNNfoReviews,
    seriesGaps: zhCNSeriesGaps,
    agent: zhCNAgent,
    dependencies: zhCNDependencies, // (fork)
    transcode: zhCNTranscode, // (fork)
  },
  en: {
    common: enCommon,
    cloud115: enCloud115, // (fork)
    connections: enConnections,
    coverMarks: enCoverMarks, // (fork)
    dataUsage: enDataUsage,
    manual: enManual,
    networkCheck: enNetworkCheck,
    feeds: enFeeds,
    fileBrowser: enFileBrowser,
    forum: enForum,
    library: enLibrary,
    lineage: enLineage,
    metadata: enMetadata,
    plugins: enPlugins,
    tasks: enTasks,
    undo: enUndo,
    settings: enSettings,
    schedules: enSchedules,
    savedQueries: enSavedQueries,
    logs: enLogs,
    nfoReviews: enNfoReviews,
    seriesGaps: enSeriesGaps,
    agent: enAgent,
    dependencies: enDependencies, // (fork)
    transcode: enTranscode, // (fork)
  },
} as const;

void i18n
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources,
    defaultNS,
    fallbackLng: "zh-CN",
    supportedLngs: [...supportedLanguages],

    interpolation: {
      escapeValue: false,
    },

    detection: {
      order: ["localStorage", "navigator"],
      lookupLocalStorage: "amane-web-language",
      caches: ["localStorage"],
    },
  });

export default i18n;
