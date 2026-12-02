# Share cover artwork

`server/share_cover.py` draws the 1200×600 compact design from `artifacts/share-link-preview/compact-review.html`. Its tile, text and wordmark stay inside the central 600×600 square (x=300–899). `wordmark.png` is the lettering mask extracted from the previous `team.png`; `qa-mark.png` is the local 问答 mask. These masks also allow an icon-only cover if the dynamic font cannot be loaded. The older 1200×630 PNGs are not used by the compact renderer.

`NotoSansSC-Bold.otf` is the unmodified Simplified Chinese subset from [Noto CJK Sans 2.004](https://github.com/notofonts/noto-cjk/blob/Sans2.004/Sans/SubsetOTF/SC/NotoSansSC-Bold.otf), bundled to render Chinese and Japanese text without relying on host fonts or network access. Copyright 2014–2021 Adobe; Noto is a trademark of Google Inc. The font is licensed under the [SIL Open Font License 1.1](OFL-Noto.txt).

Do not put actual portraits or user content in the artwork assets.
