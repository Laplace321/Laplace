# Share cover artwork

These 1200×630 PNGs adapt the approved `artifacts/share-link-preview/review.html` design: white paper grid, navy top rule, gold corners, and a centered subject above the LAPLACE wordmark. The team icon and 问答 lettering are baked in; no font files are required at runtime.

Keep the subject and wordmark in the central 630×630 region (x=285–914) so square previews retain both. `portrait.png` leaves the tile interior blank for compositing; if the tile moves, update `_PORTRAIT_BOX` in `server/share_cover.py` and its crop test together. Do not put real portraits or user content in the templates.
