import { Button, FileButton, Menu } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconPhotoUp } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  importActorImageMutation,
  importMetadataImageMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

type MetadataImageKind = "thumb" | "poster" | "extrafanart";

const ACCEPT = "image/jpeg,image/png,image/webp";

const REJECT_CODES = [
  "image_truncated",
  "image_gray_tail",
  "image_web_page",
  "image_unrecognized",
] as const;

/** 后端拒收图片时的错误码 (``detail.code``); 不是这类错误返回 undefined. */
function rejectCode(err: unknown) {
  const code = (err as { detail?: { code?: unknown } } | null)?.detail?.code;
  return REJECT_CODES.find((known) => known === code);
}

/** (fork) 影片详情: 手动导入封面 / 海报 / 剧照. 导入的图会加锁, 原有的图保留, 可在锁定处解锁. */
export function MetadataImageImportMenu({
  metadataId,
  onSuccess,
}: {
  metadataId: number;
  onSuccess: () => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const kindRef = useRef<MetadataImageKind>("thumb");
  const resetRef = useRef<() => void>(null);
  const mutation = useMutation({
    ...importMetadataImageMutation(),
    onSuccess: (data) => {
      const kind = kindRef.current;
      let message = t("detail.importImage.success");
      if (kind === "thumb" && data.poster_recropped)
        message = t("detail.importImage.successRecropped");
      notifications.show({ message, color: "teal" });
      if (data.note) notifications.show({ message: data.note, color: "yellow", autoClose: 8000 });
      onSuccess();
    },
    onError: (err) => {
      const code = rejectCode(err);
      notifications.show({
        message: code
          ? t(`importImageRejected.${code}`)
          : extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    },
    onSettled: () => resetRef.current?.(),
  });

  return (
    <FileButton
      resetRef={resetRef}
      accept={ACCEPT}
      onChange={(file) => {
        if (file)
          mutation.mutate({
            path: { metadata_id: metadataId, kind: kindRef.current },
            body: { file },
          });
      }}
    >
      {(fileProps) => (
        <Menu position="bottom-start" withinPortal>
          <Menu.Target>
            <Button
              size="xs"
              variant="light"
              leftSection={<IconPhotoUp size={14} />}
              loading={mutation.isPending}
            >
              {t("detail.importImage.action")}
            </Button>
          </Menu.Target>
          <Menu.Dropdown>
            {(["thumb", "poster", "extrafanart"] as const).map((kind) => (
              <Menu.Item
                key={kind}
                onClick={() => {
                  kindRef.current = kind;
                  fileProps.onClick();
                }}
              >
                {t(`detail.importImage.kinds.${kind}`)}
              </Menu.Item>
            ))}
          </Menu.Dropdown>
        </Menu>
      )}
    </FileButton>
  );
}

/** (fork) 演员详情: 手动导入头像. */
export function ActorImageImportButton({
  actorId,
  onSuccess,
}: {
  actorId: number;
  onSuccess: () => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const resetRef = useRef<() => void>(null);
  const mutation = useMutation({
    ...importActorImageMutation(),
    onSuccess: () => {
      notifications.show({ message: t("actors.importImage.success"), color: "teal" });
      onSuccess();
    },
    onError: (err) => {
      const code = rejectCode(err);
      notifications.show({
        message: code
          ? t(`importImageRejected.${code}`)
          : extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    },
    onSettled: () => resetRef.current?.(),
  });
  return (
    <FileButton
      resetRef={resetRef}
      accept={ACCEPT}
      onChange={(file) => {
        if (file) mutation.mutate({ path: { actor_id: actorId }, body: { file } });
      }}
    >
      {(props) => (
        <Button
          {...props}
          size="xs"
          variant="light"
          leftSection={<IconPhotoUp size={14} />}
          mt="xs"
          fullWidth
          loading={mutation.isPending}
        >
          {t("actors.importImage.action")}
        </Button>
      )}
    </FileButton>
  );
}
