import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { Stack, Text } from "@mantine/core";
import { useCallback, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import {
  batchDeleteFacetRulesMutation,
  batchFacetsMutation,
  getConfigOptions,
  listFacetRulesQueryKey,
  mergeFacetsMutation,
  renameFacetMutation,
} from "@/client/@tanstack/react-query.gen";
import type { FacetKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm, confirmWithCheckbox } from "@/lib/confirm";

export type FacetNamedTarget = { id: number; name: string };

/** 改名与合并后会同步改写影片 NFO 的分类; 其余分类不涉及 NFO 里的名字. 标签没有整理模板占位符, 不提供按模板整理. */
const NFO_SYNC_KINDS: ReadonlySet<FacetKind> = new Set<FacetKind>([
  "studio",
  "publisher",
  "series",
  "actor",
  "tag",
]);

export interface UseFacetIdentityActionsOptions {
  kind: FacetKind;
  /** 列表缓存 key (actors → listActors; catalog → listFacets). */
  listQueryKey: QueryKey;
  /** 合并确认正文; 省略时使用通用一句话. */
  mergeNotice?: (target: FacetNamedTarget, count: number) => ReactNode;
  /** 合并成功后清空多选. */
  onMerged?: () => void;
  /** 删除成功后清空多选: 被删的行已不存在, 留着选择只会让下一次提交整批 missing. */
  onDeleted?: () => void;
}

/**
 * 分类实体身份写操作 - rename / merge / delete (+ 可选删规则).
 * 简单确认经 `confirm()`; rename 仍由调用方渲染带输入的 Modal.
 */
export function useFacetIdentityActions({
  kind,
  listQueryKey,
  mergeNotice,
  onMerged,
  onDeleted,
}: UseFacetIdentityActionsOptions) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const isUserTag = kind === "user_tag";

  const [renameTarget, setRenameTarget] = useState<FacetNamedTarget | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [renameReorganize, setRenameReorganize] = useState(false);
  const { data: config } = useQuery(getConfigOptions());
  // 设置里关了「同步 NFO」后, 改名与合并都不会改 NFO, 也不会按模板整理: 确认框里不再提.
  const syncsNfo = NFO_SYNC_KINDS.has(kind) && config?.facet_dedup?.sync_nfo !== false;
  const offersReorganize = kind !== "tag";

  const invalidate = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: listQueryKey });
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
    if (!isUserTag) {
      void queryClient.invalidateQueries({ queryKey: listFacetRulesQueryKey({ path: { kind } }) });
    }
  }, [queryClient, listQueryKey, isUserTag, kind]);

  const fail = useCallback(
    (err: unknown) => {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    },
    [t],
  );

  const renameMutation = useMutation({
    ...renameFacetMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.metadataUpdated"), color: "teal" });
      setRenameTarget(null);
      invalidate();
    },
    onError: fail,
  });

  const mergeMutation = useMutation({
    ...mergeFacetsMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.metadataUpdated"), color: "teal" });
      onMerged?.();
      invalidate();
    },
    onError: fail,
  });

  const deleteMutation = useMutation({
    ...batchFacetsMutation(),
    onSuccess: (res, variables) => {
      // 只有写了剔除规则才会在下次刮削后保持删除; 两种结果的文案必须区分.
      const dropped = variables.body.add_rule === true;
      // changed 为 0 说明一条都没删掉 (并发删除或陈旧选择), 不能说「已删除」.
      if (res.changed > 0) {
        notifications.show({
          message: isUserTag
            ? t("common:toast.userTagDeleted")
            : dropped
              ? t("common:toast.facetDeletedDropped")
              : t("common:toast.facetDeleted"),
          color: "teal",
        });
      }
      if (res.missing > 0) {
        notifications.show({
          message: t("manage.batchDeleteMissing", { count: res.missing }),
          color: "yellow",
        });
      }
      onDeleted?.();
      invalidate();
    },
    onError: fail,
  });

  // 规则弹窗的勾选在 mutation 成功后由 tick 变化清空: 失败时保留, 用户不必重挑.
  const [rulesDeletedTick, setRulesDeletedTick] = useState(0);

  const deleteRuleMutation = useMutation({
    ...batchDeleteFacetRulesMutation(),
    onSuccess: (res) => {
      if (res.deleted > 0) {
        notifications.show({ message: t("common:toast.facetRuleDeleted"), color: "teal" });
      }
      if (res.missing > 0) {
        notifications.show({
          message: t("manage.batchDeleteMissing", { count: res.missing }),
          color: "yellow",
        });
      }
      setRulesDeletedTick((v) => v + 1);
      invalidate();
    },
    onError: fail,
  });

  const openRename = useCallback((target: FacetNamedTarget) => {
    setRenameTarget(target);
    setRenameValue(target.name);
    setRenameReorganize(false);
  }, []);

  const closeRename = useCallback(() => setRenameTarget(null), []);

  const submitRename = useCallback(() => {
    if (!renameTarget) return;
    const name = renameValue.trim();
    if (!name) return;
    renameMutation.mutate({
      path: { kind, facet_id: renameTarget.id },
      body: syncsNfo && offersReorganize ? { name, reorganize: renameReorganize } : { name },
    });
  }, [
    renameTarget,
    renameValue,
    renameReorganize,
    renameMutation,
    kind,
    syncsNfo,
    offersReorganize,
  ]);

  /** 批量删除: 单行按钮与多选都走这里, 后者一次请求处理整批. */
  const openDelete = useCallback(
    async (targets: FacetNamedTarget[]) => {
      if (targets.length === 0) return;
      const ids = targets.map((target) => target.id);
      const single = targets.length === 1;
      const message = single
        ? isUserTag
          ? t("manage.deleteUserTagBody", { name: targets[0].name })
          : t("manage.deleteFacetBody", { name: targets[0].name })
        : t("manage.deleteFacetsBody", { count: targets.length });
      if (isUserTag) {
        const ok = await confirm({
          title: t("common:actions.delete"),
          message,
          confirmLabel: t("common:actions.delete"),
        });
        if (!ok) return;
        deleteMutation.mutate({ path: { kind }, body: { facet_ids: ids, action: "delete" } });
        return;
      }
      // 用户标签不进规则表, 没有这个选项; add_rule 是请求级选项, 对整批统一成立.
      const { ok, checked } = await confirmWithCheckbox({
        title: t("common:actions.delete"),
        message,
        confirmLabel: t("common:actions.delete"),
        checkbox: { label: t("manage.deleteFacetAddRule") },
      });
      if (!ok) return;
      deleteMutation.mutate({
        path: { kind },
        body: { facet_ids: ids, action: "delete", add_rule: checked },
      });
    },
    [isUserTag, t, deleteMutation, kind],
  );

  const openMerge = useCallback(
    async (target: FacetNamedTarget, selected: Set<number>) => {
      const sources = [...selected].filter((id) => id !== target.id);
      if (sources.length === 0) {
        notifications.show({
          message: t("manage.mergeNeedSources"),
          color: "yellow",
        });
        return;
      }
      const body = mergeNotice
        ? mergeNotice(target, sources.length)
        : t("manage.mergeConfirmBody", { count: sources.length });
      const common = {
        title: t("manage.mergeConfirm"),
        confirmLabel: t("common:actions.confirm"),
        danger: false,
        confirmColor: "yellow",
      };
      let reorganize = false;
      if (syncsNfo) {
        const message = (
          <Stack gap="xs">
            <div>{body}</div>
            <Text size="xs" c="dimmed">
              {t("manage.syncNfoNote")}
            </Text>
            {offersReorganize && (
              <Text size="xs" c="dimmed">
                {t("manage.reorganizeWarning")}
              </Text>
            )}
          </Stack>
        );
        if (offersReorganize) {
          const result = await confirmWithCheckbox({
            ...common,
            message,
            checkbox: { label: t("manage.reorganizeLabel") },
          });
          if (!result.ok) return;
          reorganize = result.checked;
        } else if (!(await confirm({ ...common, message }))) {
          return;
        }
      } else if (!(await confirm({ ...common, message: body }))) {
        return;
      }
      mergeMutation.mutate({
        path: { kind },
        body:
          syncsNfo && offersReorganize
            ? { target_id: target.id, source_ids: sources, reorganize }
            : { target_id: target.id, source_ids: sources },
      });
    },
    [mergeNotice, mergeMutation, kind, t, syncsNfo, offersReorganize],
  );

  // 规则删除在弹窗内自带 loading, 不进 busy: 否则背景列表的批量按钮会一起转圈.
  const busy = renameMutation.isPending || mergeMutation.isPending || deleteMutation.isPending;

  return {
    isUserTag,
    invalidate,
    renameTarget,
    renameValue,
    setRenameValue,
    openRename,
    closeRename,
    submitRename,
    /** 改名框里是否展示「同时按模板整理」(仅会同步 NFO 的分类). */
    syncsNfo,
    /** 改名框里是否有「同时按模板整理」勾选 (标签只有 NFO 说明). */
    offersReorganize,
    renameReorganize,
    setRenameReorganize,
    renamePending: renameMutation.isPending,
    openDelete,
    deletePending: deleteMutation.isPending,
    openMerge,
    mergePending: mergeMutation.isPending,
    /** 规则删除同样只有批量入口: 单行撤销传单元素数组. */
    deleteRules: (ruleIds: number[]) =>
      deleteRuleMutation.mutate({ path: { kind }, body: { rule_ids: ruleIds } }),
    deleteRulePending: deleteRuleMutation.isPending,
    rulesDeletedTick,
    busy,
  };
}
