import { Menu, MultiSelect, Stack, Text } from "@mantine/core";
import { type ReactNode, useCallback, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { CacheKind, ScrapePart } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { useConfig } from "@/hooks/use-config";

/**
 * (fork) 影片重刮的选项: 整部 / 强制 / 只重做一部分 / 只补指定站. 影片详情页、影片列表 (单条与批量)、
 * 媒体库批量共用这一组, 请求体经 `scrapeBody` 统一生成.
 */
export interface ScrapeChoice {
  useCache: CacheKind[];
  /** 只重做的部分; 空 = 整部. */
  parts: ScrapePart[];
  /** 只补抓这些站 (同时强制重新请求); 空 = 照常. */
  onlySites: string[];
}

const DEFAULT_CACHE: CacheKind[] = ["metadata", "trans"];

export const SCRAPE_NORMAL: ScrapeChoice = { useCache: DEFAULT_CACHE, parts: [], onlySites: [] };
export const SCRAPE_FORCE: ScrapeChoice = { useCache: [], parts: [], onlySites: [] };
export const SCRAPE_IMAGES: ScrapeChoice = {
  useCache: DEFAULT_CACHE,
  parts: ["images"],
  onlySites: [],
};
/** 只重译要跳过译文缓存, 否则命中缓存什么都不会变. */
export const SCRAPE_TRANSLATION: ScrapeChoice = {
  useCache: ["metadata"],
  parts: ["translation"],
  onlySites: [],
};
export const SCRAPE_METADATA: ScrapeChoice = {
  useCache: DEFAULT_CACHE,
  parts: ["metadata"],
  onlySites: [],
};

export function scrapeSitesChoice(onlySites: string[]): ScrapeChoice {
  return { useCache: DEFAULT_CACHE, parts: [], onlySites };
}

/** 提交体里与重刮范围有关的几项 (空的不带, 默认请求与以前完全一样). */
export function scrapeBody(choice: ScrapeChoice) {
  return {
    use_cache: choice.useCache,
    ...(choice.parts.length > 0 ? { parts: choice.parts } : {}),
    ...(choice.onlySites.length > 0
      ? { only_sites: choice.onlySites, fresh_sites: choice.onlySites, no_organize: true }
      : {}),
  };
}

interface ScrapeItemDef {
  key: string;
  choice: ScrapeChoice;
  label: string;
  desc: string;
}

/** 下拉里每一项的文字 (分体按钮与菜单共用). */
export function useScrapeItemDefs(): { whole: ScrapeItemDef[]; parts: ScrapeItemDef[] } {
  const { t } = useTranslation("common");
  return useMemo(
    () => ({
      whole: [
        {
          key: "normal",
          choice: SCRAPE_NORMAL,
          label: t("actions.scrapeNormal"),
          desc: t("actions.scrapeNormalDesc"),
        },
        {
          key: "force",
          choice: SCRAPE_FORCE,
          label: t("actions.scrapeForce"),
          desc: t("actions.scrapeForceDesc"),
        },
      ],
      parts: [
        {
          key: "images",
          choice: SCRAPE_IMAGES,
          label: t("actions.scrapeImages"),
          desc: t("actions.scrapeImagesDesc"),
        },
        {
          key: "translation",
          choice: SCRAPE_TRANSLATION,
          label: t("actions.scrapeTranslation"),
          desc: t("actions.scrapeTranslationDesc"),
        },
        {
          key: "metadata",
          choice: SCRAPE_METADATA,
          label: t("actions.scrapeMetadata"),
          desc: t("actions.scrapeMetadataDesc"),
        },
      ],
    }),
    [t],
  );
}

function ItemText({ label, desc }: { label: string; desc: string }) {
  return (
    <>
      <Text size="sm">{label}</Text>
      <Text size="xs" c="dimmed">
        {desc}
      </Text>
    </>
  );
}

/** 「只重做一部分」的几项 + 「只补指定站」; 不含整部与强制 (它们在各处菜单里已有). */
export function ScrapePartItems({
  onScrape,
  onPickSites,
}: {
  onScrape: (choice: ScrapeChoice) => void;
  onPickSites: () => void;
}) {
  const { t } = useTranslation("common");
  const { parts } = useScrapeItemDefs();
  return (
    <>
      {parts.map((item) => (
        <Menu.Item key={item.key} onClick={() => onScrape(item.choice)}>
          <ItemText label={item.label} desc={item.desc} />
        </Menu.Item>
      ))}
      <Menu.Item onClick={onPickSites}>
        <ItemText label={t("actions.scrapeSites")} desc={t("actions.scrapeSitesDesc")} />
      </Menu.Item>
    </>
  );
}

/** 整部 / 强制 / 分隔 / 只重做一部分: 影片列表的行菜单与批量菜单共用. */
export function ScrapeMenuItems({
  onScrape,
  onPickSites,
}: {
  onScrape: (choice: ScrapeChoice) => void;
  onPickSites: () => void;
}) {
  const { t } = useTranslation("common");
  const { whole } = useScrapeItemDefs();
  return (
    <>
      {whole.map((item) => (
        <Menu.Item key={item.key} onClick={() => onScrape(item.choice)}>
          <ItemText label={item.label} desc={item.desc} />
        </Menu.Item>
      ))}
      <Menu.Divider />
      <Menu.Label>{t("actions.scrapePartsLabel")}</Menu.Label>
      <ScrapePartItems onScrape={onScrape} onPickSites={onPickSites} />
    </>
  );
}

/** 配置里出现过的来源站 (各类型的路由与兜底路由), 去掉旧 NFO. */
function useSiteOptions(): string[] {
  const { data: config } = useConfig();
  return useMemo(() => {
    const routes = [
      ...Object.values(config?.scraping?.content_routes ?? {}),
      ...Object.values(config?.scraping?.rescue_routes ?? {}),
    ];
    const sites = new Set<string>();
    for (const route of routes) {
      for (const site of route ?? []) {
        if (site !== "local_nfo") sites.add(site);
      }
    }
    return [...sites].toSorted();
  }, [config]);
}

/**
 * 「只补指定站」的选站弹窗. 菜单点开后会卸载, 弹窗必须由页面自己持有: `pick(run)` 打开, 确认后以选中的站调用 `run`.
 * 渲染返回的 `modal`.
 */
export function useScrapeSitesPicker(): {
  pick: (run: (sites: string[]) => void) => void;
  modal: ReactNode;
} {
  const { t } = useTranslation("common");
  const options = useSiteOptions();
  const [run, setRun] = useState<((sites: string[]) => void) | null>(null);
  const [sites, setSites] = useState<string[]>([]);
  const pick = useCallback((fn: (sites: string[]) => void) => setRun(() => fn), []);
  const close = () => setRun(null);
  const modal = (
    <FormModal
      opened={run !== null}
      onClose={close}
      onExitTransitionEnd={() => setSites([])}
      title={t("scrapeSites.title")}
      size="simple"
      submitLabel={t("scrapeSites.submit")}
      submitDisabled={sites.length === 0}
      onSubmit={() => {
        run?.(sites);
        close();
      }}
    >
      <Stack gap="xs">
        <MultiSelect
          label={t("scrapeSites.label")}
          description={t("scrapeSites.hint")}
          placeholder={t("scrapeSites.placeholder")}
          data={options}
          value={sites}
          onChange={setSites}
          searchable
          clearable
          nothingFoundMessage={t("scrapeSites.none")}
        />
      </Stack>
    </FormModal>
  );
  return { pick, modal };
}
