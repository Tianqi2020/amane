// (fork) TMDB 接口条款要求在应用的「关于」处原文注明这句话, 不翻译.
import { Anchor, Menu } from "@mantine/core";

export function TmdbCredit() {
  return (
    <Menu.Label>
      This product uses the{" "}
      <Anchor href="https://www.themoviedb.org/" target="_blank" rel="noreferrer" inherit>
        TMDB
      </Anchor>{" "}
      API but is not endorsed or certified by TMDB.
    </Menu.Label>
  );
}
