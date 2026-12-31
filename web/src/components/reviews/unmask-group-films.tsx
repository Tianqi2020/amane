// (fork) 打码处一组里的影片: 按现在怎么定的分块列 (待审在前), 各写处数.
import { Badge, Checkbox, Group, Stack, Text } from "@mantine/core";
import { Fragment } from "react";
import { useTranslation } from "react-i18next";
import type { UnmaskGroup, UnmaskGroupFilm, UnmaskGroupFilmState } from "@/client/types.gen";
import { OriginLink } from "@/components/common/origin-link";
import { ExpandableFilms } from "@/components/reviews/expandable-films";
import { toneColor } from "@/lib/ui-colors";
import classes from "./unmask-group-films.module.css";

const FILM_LINKS = 12;

const FILM_STATE_COLOR: Record<UnmaskGroupFilmState, string> = {
  pending: toneColor("warning"),
  llm: toneColor("progress"),
  word_manual: toneColor("success"),
  film_manual: toneColor("neutral"),
};

const STATE_ORDER = Object.keys(FILM_STATE_COLOR) as UnmaskGroupFilmState[];

const stateOf = (film: UnmaskGroupFilm) => film.state ?? "pending";
const keyOf = (film: UnmaskGroupFilm) => `${film.metadata_id}:${stateOf(film)}:${film.fill ?? ""}`;

export interface UnmaskFilmBlock {
  state: UnmaskGroupFilmState;
  /** 处数 (同一部片可能有几处). */
  spans: number;
  films: UnmaskGroupFilm[];
}

/** 一组按现在怎么定的分块, 没有的块不列. */
export function unmaskFilmBlocks(group: UnmaskGroup): UnmaskFilmBlock[] {
  return STATE_ORDER.map((state) => {
    const films = group.films.filter((film) => stateOf(film) === state);
    return { state, films, spans: films.reduce((sum, film) => sum + (film.count ?? 1), 0) };
  }).filter((block) => block.films.length > 0);
}

/** 一处各候选的模型打分, 如「校 86% · 学 83% · 中 无分」. */
export function UnmaskScores({ scores }: { scores: Record<string, number | null> }) {
  const { t } = useTranslation("nfoReviews");
  const list = Object.entries(scores)
    .map(([option, score]) =>
      score == null
        ? t("unmask.noScore", { option })
        : t("unmask.scoreItem", { option, percent: Math.round(score * 100) }),
    )
    .join(" · ");
  return (
    <Text size="xs" c="dimmed">
      {t("unmask.scores", { list })}
    </Text>
  );
}

/** 番号后面的说明: 已判过的写「幼（大模型）」, 定为不填的写「保留打码（单独定）」; 同一部有几处时写处数. */
function FilmNote({ film }: { film: UnmaskGroupFilm }) {
  const { t } = useTranslation("nfoReviews");
  const state = stateOf(film);
  const spans = film.count ?? 1;
  return (
    <>
      {state !== "pending" && (
        <Text size="xs" c={FILM_STATE_COLOR[state]} style={{ whiteSpace: "nowrap" }}>
          {t("unmask.groups.filmState", {
            fill: film.fill ?? t("unmask.groups.keepAll"),
            state: t(`unmask.groups.state.${state}`),
          })}
        </Text>
      )}
      {spans > 1 && (
        <Text size="xs" c="dimmed" style={{ whiteSpace: "nowrap" }}>
          {t("unmask.groups.count", { count: spans })}
        </Text>
      )}
      {(film.scores ?? []).map((scores, index) => {
        const model = film.score_models?.[index];
        return (
          <Fragment key={index}>
            <UnmaskScores scores={scores} />
            {model && (
              <Text size="xs" c="dimmed">
                {t("unmask.scoredBy", { model })}
              </Text>
            )}
          </Fragment>
        );
      })}
    </>
  );
}

function FilmLinks({ films }: { films: readonly UnmaskGroupFilm[] }) {
  return (
    <ExpandableFilms
      films={films}
      limit={FILM_LINKS}
      render={(film) => (
        <Group key={keyOf(film)} gap={4} wrap="nowrap">
          <OriginLink
            kind="meta"
            id={film.metadata_id}
            style={{
              color: "var(--mantine-color-anchor)",
              fontSize: "var(--mantine-font-size-xs)",
            }}
          >
            {film.number}
          </OriginLink>
          <FilmNote film={film} />
        </Group>
      )}
    />
  );
}

/** 判定按部写 (这部里这一组的每一处): 同一部几块里都有时, 勾一处都亮. */
function FilmPicker({
  films,
  label,
  chosen,
  onChange,
  disabled,
}: {
  films: readonly UnmaskGroupFilm[];
  label: string;
  chosen: readonly number[];
  onChange: (next: number[]) => void;
  disabled: boolean;
}) {
  return (
    <div role="group" aria-label={label} className={classes.grid}>
      {films.map((film) => {
        const checked = chosen.includes(film.metadata_id);
        return (
          <Checkbox
            key={keyOf(film)}
            size="xs"
            checked={checked}
            disabled={disabled}
            classNames={{ labelWrapper: classes.labelWrapper }}
            onChange={() =>
              onChange(
                checked
                  ? chosen.filter((id) => id !== film.metadata_id)
                  : [...chosen, film.metadata_id],
              )
            }
            label={
              <Group gap={6} wrap="nowrap">
                <Text size="xs" fw={600} style={{ whiteSpace: "nowrap" }}>
                  {film.number}
                </Text>
                <FilmNote film={film} />
                {film.title != null && (
                  <Text size="xs" c="dimmed" truncate title={film.title} style={{ minWidth: 0 }}>
                    {film.title}
                  </Text>
                )}
              </Group>
            }
          />
        );
      })}
    </div>
  );
}

/** ``picking`` 时每部前面是勾选格 (只改勾选的), 否则是链到详情的番号. */
export function UnmaskGroupFilms({
  blocks,
  picking,
  chosen,
  onChange,
  disabled,
}: {
  blocks: readonly UnmaskFilmBlock[];
  picking: boolean;
  chosen: readonly number[];
  onChange: (next: number[]) => void;
  disabled: boolean;
}) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Stack gap={6}>
      {blocks.map((block) => {
        const label = t(`unmask.groups.block.${block.state}`, { num: block.spans });
        const badge = (
          <Badge size="sm" variant="light" color={FILM_STATE_COLOR[block.state]}>
            {label}
          </Badge>
        );
        return picking ? (
          <Stack key={block.state} gap={4}>
            <Group gap={6}>{badge}</Group>
            <FilmPicker
              films={block.films}
              label={label}
              chosen={chosen}
              onChange={onChange}
              disabled={disabled}
            />
          </Stack>
        ) : (
          <Group key={block.state} gap={6} wrap="wrap">
            {badge}
            <FilmLinks films={block.films} />
          </Group>
        );
      })}
    </Stack>
  );
}
